"""Grants: what a caller other than the user may do with grovy's commands (docs/commands.md, "Authority").

Rules use Claude Code's permission syntax: `command` or `command(resource)`, in `allow` / `ask` / `deny` lists.

    session.list              that command, whatever it names
    session.*                 every command on sessions
    *                         every command
    session.stop(self)        stopping the calling session itself
    session.stop(t*)          ... a session whose name starts with t
    page.remove(self/*)       removing a page the calling session published (a page is matched by its id and SESSION/NAME)

In a resource, `*` matches anything but `/`, `**` anything, `?` one character but `/`; a leading `self` is the caller's
own session (never matches for a caller outside one). Paths will match the same way once there is a path type
(`files.remove(~/dev/**)`, after canonicalisation).

Sources, for every caller that isn't the user: the built-in defaults (allow everything), then
~/.config/grovy/grants.json, then the session's own (given at start, kept in sessions.json). Any source may say
`"defaults": false` to drop the built-in allow-all, so that what no rule matches is denied.

    {"allow": [...], "ask": [...], "deny": [...], "defaults": true,     every session (and unidentified callers)
     "sessions": {"NAME": {"allow": [...], ...}}}                        one session

For each resource: deny > ask > allow > (nothing matched) deny. A call naming several: any deny denies it, any ask
asks once for all of them. The user is never subject to grants; commands marked user_only (and NEVER) are never
granted to anyone else, whatever the files say. A grants.json that can't be read or holds a bad rule denies every
call that isn't the user's (fail closed), saying why.
"""
import os
import re

from . import core

KINDS = ("allow", "ask", "deny")
DEFAULTS = {"allow": ["*"]}   # defaults are permissive: grovy protects the user's decisions, not a fence around Claude
# Never granted to a caller other than the user, whatever a grants file says (besides commands marked user_only).
# Reserved for what later phases add: answering permissions, forcing a prompt, enabling plugins, editing grants and
# the login link. Answering an ask is ask.answer, which is user_only.
NEVER = frozenset({"permission.answer", "prompt.force", "plugin.enable", "grant.set", "grant.remove", "login.get"})

RULE_RE = re.compile(r"([a-z0-9_*?-]+(?:\.[a-z0-9_*?-]+){0,3})(?:\((.+)\))?\Z")


class GrantsError(ValueError):
    pass


def _glob(pattern):
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        out.append("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c))
        i += 1
    return "".join(out)


class Rule:
    def __init__(self, text):
        if not isinstance(text, str):
            raise GrantsError(f"rule {text!r}: a string such as session.stop(self)")
        m = RULE_RE.fullmatch(text.strip())
        if not m:
            raise GrantsError(f"rule {text!r}: command or command(resource), e.g. session.* or session.stop(self)")
        self.text = text.strip()
        self.command = re.compile(_glob(m.group(1)) + r"\Z")
        self.resource = m.group(2)
        if self.resource is not None and not self.resource.strip():
            raise GrantsError(f"rule {text!r}: empty resource")
        self._rx = re.compile(_glob(self.resource) + r"\Z") if self.resource is not None else None

    def matches(self, name, value_names, caller):
        """Whether this rule covers command `name` on a resource known by `value_names` (None: no resource)."""
        if not self.command.match(name):
            return False
        if self.resource is None:
            return True
        if value_names is None:
            return False
        pat = self.resource
        if pat == "self" or pat.startswith("self/"):
            if not caller.session:
                return False
            rx = re.compile(re.escape(caller.session) + _glob(pat[4:]) + r"\Z")
        else:
            rx = self._rx
        return any(isinstance(v, str) and rx.match(v) for v in value_names)


def parse(obj, where):
    """{"allow", "ask", "deny", "defaults"} -> ({kind: [Rule]}, defaults) or GrantsError."""
    if not isinstance(obj, dict):
        raise GrantsError(f"{where}: an object with allow/ask/deny lists")
    out = {}
    for k in KINDS:
        v = obj.get(k, [])
        if not isinstance(v, list):
            raise GrantsError(f"{where}.{k}: a list of rules")
        out[k] = [Rule(r) for r in v]
    d = obj.get("defaults", True)
    if not isinstance(d, bool):
        raise GrantsError(f"{where}.defaults: true or false")
    return out, d


def path():
    return os.path.join(core.config_dir(), "grants.json")


_cache = {"key": None, "val": None}
_listeners = []   # weak references to callables run when grants.json changes (objects.Objects.grants_changed)


def on_change(fn):
    """Call `fn()` whenever grants.json is found changed (read again, or newly broken); held weakly."""
    import weakref
    _listeners.append(weakref.WeakMethod(fn) if hasattr(fn, "__self__") else weakref.ref(fn))


def _changed(old_key):
    if old_key is None:
        return   # the first read is no change
    for r in list(_listeners):
        fn = r()
        if fn is None:
            _listeners.remove(r)
            continue
        try:
            fn()
        except Exception:
            pass


def load_file():
    """grants.json as {"all": (rules, defaults), "sessions": {name: (rules, defaults)}}; None when there is none.
    Raises GrantsError when it can't be read or holds a bad rule (the caller fails closed)."""
    p = path()
    try:
        st = os.stat(p)
    except FileNotFoundError:
        if _cache["key"] not in (None, "none"):
            old = _cache["key"]
            _cache.update(key="none", val=None)
            _changed(old)
        else:
            _cache.update(key="none", val=None)
        return None
    except OSError as e:
        raise GrantsError(f"{p}: {e}")
    key = (p, st.st_mtime_ns, st.st_size, st.st_ino)
    if _cache["key"] == key:
        if isinstance(_cache["val"], GrantsError):
            raise _cache["val"]
        return _cache["val"]
    import json
    try:
        try:
            with open(p) as f:
                raw = json.load(f)
        except (OSError, ValueError) as e:
            raise GrantsError(f"{p}: {e}")
        if not isinstance(raw, dict):
            raise GrantsError(f"{p}: an object")
        val = {"all": parse(raw, "grants.json"), "sessions": {}}
        per = raw.get("sessions", {})
        if not isinstance(per, dict):
            raise GrantsError("grants.json.sessions: an object of session name -> rules")
        for name, obj in per.items():
            val["sessions"][name] = parse(obj, f"grants.json.sessions.{name}")
    except GrantsError as e:
        old = _cache["key"]
        _cache.update(key=key, val=e)
        _changed(old)
        raise
    old = _cache["key"]
    _cache.update(key=key, val=val)
    _changed(old)
    return val


def sources(caller, own=None, names=()):
    """The rule sets that apply to `caller` (not the user), most general first; the built-in defaults first unless a
    source drops them. `own`: the session's own grants from sessions.json (dict) or None; `names`: the session's
    name and its old ones (a section under an old name follows the rename). Raises GrantsError."""
    sets, keep = [], True
    f = load_file()
    if f is not None:
        rules, d = f["all"]
        sets.append(rules)
        keep = keep and d
        for n in dict.fromkeys(n for n in names if n):
            if n in f["sessions"]:
                rules, d = f["sessions"][n]
                sets.append(rules)
                keep = keep and d
    if own is not None:
        rules, d = parse(own, f"the grants of session {caller.session}")
        sets.append(rules)
        keep = keep and d
    if keep:
        sets.insert(0, parse(DEFAULTS, "defaults")[0])
    return sets


def decide_one(sets, name, value_names, caller):
    """One resource (or none: value_names None): "deny" | "ask" | "allow", and the rule that decided it."""
    for kind in ("deny", "ask", "allow"):
        for rules in sets:
            for r in rules[kind]:
                if r.matches(name, value_names, caller):
                    return kind, r.text
    return "deny", None


def decide(sets, name, resources, caller):
    """resources: [(type, [names it may be matched by])]. Returns (decision, why)."""
    if not resources:
        d, rule = decide_one(sets, name, None, caller)
        return d, (f"rule {rule}" if rule else "no rule allows it")
    worst, why = "allow", []
    rank = {"allow": 0, "ask": 1, "deny": 2}
    for _, names in resources:
        d, rule = decide_one(sets, name, names, caller)
        label = names[0] if names else "?"
        if rank[d] > rank[worst]:
            worst, why = d, []
        if d == worst:
            why.append(f"{label}: " + (f"rule {rule}" if rule else "no rule allows it"))
    return worst, "; ".join(why)
