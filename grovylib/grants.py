"""Grants: what a caller other than the user may do with grovy's commands (docs/commands.md, "Authority").

Rules use Claude Code's permission syntax: `command` or `command(resource)`, in `allow` / `ask` / `deny` lists.

    session.list              that command, whatever it names
    session.*                 every command on sessions
    *                         every command
    session.stop(self)        stopping the calling session itself
    session.stop(t*)          ... a session whose name starts with t
    page.remove(self/*)       removing a page the calling session published (a page is matched by its id and SESSION/NAME)

A rule may carry a condition, a twig over the call (grovylib/fns.py, CONDITION_INPUT): it then applies only when the
condition gives exactly true. It fails closed: Unknown, Err, anything but a bool means an allow rule doesn't apply
and an ask or deny rule does.

    {"rule": "session.send(self)", "when": "_.now % 86400 < 64800"}

In a resource, `*` matches anything but `/`, `**` anything, `?` one character but `/`; a leading `self` is the caller's
own session (never matches for a caller outside one). A path (grovy:path) is matched in its canonical form (~ expanded,
absolute, realpath), so a rule names it absolutely: `session.new(/home/me/dev/**)`. An entry (grovy:entry, what
files.rename/remove act on) has its folder canonical and its last part as given: a link is named, not its target.
A tree (grovy:tree, a folder and everything below it: a recursive remove, a folder renamed) is matched by
Rule.matches_tree: a deny or ask rule that could match anything below counts, an allow rule only if it covers it all.
A network address (grovy:address, what the http client connects to: `CLASS/IP:PORT`, CLASS one of public, loopback,
private, linklocal; plugins/_http_client.py) that isn't public is **not covered by the built-in allow-all** for any
caller but the user and `local` (your terminal's programs): a session, a rule of a session, another machine's
caller or a plugin reaches your machine's own services, your LAN or a cloud metadata endpoint only where a rule of
grants.json (or a session's own, which only narrows) allows it: `{"allow": ["http.*(loopback/127.0.0.1:8080)"]}`,
`{"allow": [{"rule": "http.*", "when": "..."}]}`. Default closed, opened by an ordinary allow rule.
Not a boundary against a caller that may run programs (exec.new, FULL_POWER below: it can run curl).

Sources, for every caller that isn't the user: the built-in defaults (allow everything), then
~/.config/grovy/grants.json, then the session's own (given at start, kept in sessions.json). Any source may say
`"defaults": false` to drop the built-in allow-all, so that what no rule matches is denied.

    {"allow": [...], "ask": [...], "deny": [...], "defaults": true,     every session (and unidentified callers)
     "sessions": {"NAME": {"allow": [...], ...}},                        one session
     "peers": {"hub": {...}, "hub/session:abc": {...}}}                  callers another machine (a hub) forwards

For each resource: deny > ask > allow > (nothing matched) deny. A call naming several: any deny denies it, any ask
asks once for all of them. The user is never subject to grants; commands marked user_only (and NEVER) are never
granted to anyone else, whatever the files say, nor is a path in grovy's own folders (protect.py, Registry.decide).
A grants.json that can't be read or holds a bad rule denies every
call that isn't the user's (fail closed), saying why.
"""
import os
import re

from . import core

KINDS = ("allow", "ask", "deny")
# What acts on another session asks you first by default: allowed only on the caller's own session (`self`) and on a
# session it started itself (a resource's `by`, the starter's current name while that is still the same session:
# Registry.decide). Typing into it, asking it, interrupting or restarting it, taking back a message queued for it
# (CROSS_SESSION) ask for a caller outside any session (`local`, a terminal) too. Stopping, renaming or forgetting it
# (SESSION_ONLY) ask only when a session acts on another one: your terminal stays the way to stop a session when the
# phone can't (a forwarded caller's own hub checks its sessions). grants.json can't loosen this but by dropping the
# defaults ("defaults": false).
_OTHER = ("c.resources.any(r => r.type == \"grovy:session\" && r.value != c.caller.session "
          "&& r.by != c.caller.session)")
OTHER_SESSION = "c => c.caller.session == null || " + _OTHER
SESSION_OTHER_SESSION = "c => c.caller.session != null && " + _OTHER
CROSS_SESSION = ("prompt.send", "prompt.side.send", "prompt.cancel", "session.cancel", "session.restart")
SESSION_ONLY = ("session.stop", "session.rename", "session.remove")
DEFAULTS = {"allow": ["*"],   # defaults are permissive: grovy protects the user's decisions, not a fence around Claude
            "ask": [{"rule": n, "when": OTHER_SESSION} for n in CROSS_SESSION]
                   + [{"rule": n, "when": SESSION_OTHER_SESSION} for n in SESSION_ONLY]}
# A command defined with other_session= (registry.define; a plugin's grovy.define) gets the same default ask on what
# it names of another session (a domain type that names its session: grovy.type(..., in_session=True)): "ask" like
# CROSS_SESSION, "ask_sessions" like SESSION_ONLY. Part of the defaults: dropped with them, never loosened otherwise.
OTHER_SESSION_ASKS = {"ask": OTHER_SESSION, "ask_sessions": SESSION_OTHER_SESSION}
# Never granted to a caller other than the user, whatever a grants file says (besides commands marked user_only).
# Reserved for what later phases add: answering permissions, forcing a prompt, enabling plugins, editing grants and
# the login link. Answering an ask is ask.answer, which is user_only.
NEVER = frozenset({"permission.answer", "prompt.force", "plugin.enable", "grant.set", "grant.remove", "login.get"})
# Never for a caller another machine forwards (peer:...): what would leave authority behind here, acting later on its
# behalf (a rule's actions would run, and could be forwarded on, after the call that made it), or start or drive a
# Claude here (a session it starts would run on this machine's grants, not the forwarding session's; typing into one
# is a user turn). The user, forwarded by a hub, is the user and isn't affected.
NOT_FORWARDED = frozenset({"rule.new", "rule.set", "session.new", "session.resume", "session.restart",
                           "session.rename", "prompt.send", "prompt.side.send"})

# A command with the user's full power (registry.define full_power=True: exec.new runs any program, which can do
# anything you can, as you): what grants would otherwise hold a session to aren't boundaries against it. So beyond
# what the grants decide: refused to another machine's callers (like NOT_FORWARDED; the user forwarded by a hub is the
# user); refused to a session the user narrowed (grants of its own: a grants.json "sessions" section or grants given
# at its start) unless those name it explicitly in an allow rule (`exec.new` or `exec.*`, not `*`); and a rule a
# session made asks (so, since a rule never asks, is refused) unless an allow rule of grants.json names it explicitly
# (registry.Registry.decide).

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


# A network address a command connects to ("CLASS/IP:PORT"): one that isn't public isn't covered by the built-in
# defaults' allow-all for a caller other than the user and `local` (only a rule of grants.json allows it).
ADDRESS = "grovy:address"
ADDRESS_OPEN = ("local",)   # principals the built-in allow-all covers a non-public address for (and the user)


def restricted(t, names, caller):
    """A non-public network address, for a caller the built-in allow-all doesn't cover it for."""
    return t == ADDRESS and caller.principal not in ADDRESS_OPEN and not (
        names and isinstance(names[0], str) and names[0].startswith("public/"))


# A resource of this type is a folder and everything below it (a recursive remove, a folder renamed): decided by
# Rule.matches_tree, so a rule on something inside can't be bypassed by acting on a folder above it.
TREE = "grovy:tree"


def _glob_tokens(pattern):
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append("**")
            i += 2
        else:
            out.append(pattern[i])
            i += 1
    return out


def _glob_after(pattern, prefix):
    """The positions in glob `pattern` (as tokens) a match can be at after reading `prefix`: empty when no string
    starting with `prefix` can match it."""
    toks = _glob_tokens(pattern)

    def close(states):
        out, todo = set(), list(states)
        while todo:
            i = todo.pop()
            if i in out:
                continue
            out.add(i)
            if i < len(toks) and toks[i] in ("*", "**"):
                todo.append(i + 1)   # (matching nothing)
        return out
    states = close({0})
    for ch in prefix:
        nxt = set()
        for i in states:
            if i >= len(toks):
                continue
            t = toks[i]
            if t == "**" or (t == "*" and ch != "/"):
                nxt.add(i)
            elif (t == "?" and ch != "/") or t == ch:
                nxt.add(i + 1)
        states = close(nxt)
        if not states:
            break
    return states


def _glob_rest(pattern, i):
    """Whether what is left of glob `pattern` from token i on matches every string (only `**` tokens are left)."""
    toks = _glob_tokens(pattern)
    return i < len(toks) and all(t == "**" for t in toks[i:])


# What a rule's `when` gets: the call being decided. `args` is Unknown where the arguments aren't known (a handle's
# origin, checked again on every use), so a condition on them fails closed there. A resource's `by`: for a session of
# this machine started by another session (session.new), that starter's current name while it is still the same
# session (its sessions.json `created`); else null (another machine's session: null).
CONDITION_INPUT = {"type": "object", "additionalProperties": False, "required": ["caller", "command", "now"],
                   "properties": {
                       "caller": {"type": "object", "additionalProperties": False, "properties": {
                           "principal": {"type": "string"}, "session": {"type": ["string", "null"]},
                           "rule": {"type": ["string", "null"]}}},
                       "command": {"type": "string"},
                       "args": {"type": "object"},
                       "resource": {"type": ["string", "null"]},
                       "resources": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                                 "properties": {"type": {"type": "string"},
                                                                                "value": {"type": "string"},
                                                                                "by": {"type": ["string", "null"]}}}},
                       "now": {"type": "number"}}}


class Rule:
    def __init__(self, text):
        self.when = self.when_text = None
        if isinstance(text, dict):   # {"rule": "...", "when": "twig"}: a rule with a condition
            extra = set(text) - {"rule", "when"}
            if extra or not isinstance(text.get("when"), (str, list)):
                raise GrantsError(f"rule {text!r}: {{\"rule\": \"command(resource)\", \"when\": \"twig condition\"}}")
            from . import fns, schema
            try:
                self.when = fns.compile_fn(text["when"], CONDITION_INPUT, path="when")
            except schema.SchemaError as e:
                raise GrantsError(f"rule {text.get('rule')!r}: its condition: {e}")
            except (ValueError, ArithmeticError, RecursionError) as e:   # never a traceback out of loading grants
                raise GrantsError(f"rule {text.get('rule')!r}: its condition: {type(e).__name__}: {e}"[:500])
            self.when_text = text["when"] if isinstance(text["when"], str) else fns.text(self.when)
            text = text.get("rule")
        if not isinstance(text, str):
            raise GrantsError(f"rule {text!r}: a string such as session.stop(self)")
        m = RULE_RE.fullmatch(text.strip())
        if not m:
            raise GrantsError(f"rule {text!r}: command or command(resource), e.g. session.* or session.stop(self)")
        self.text = text.strip()
        self.pattern = m.group(1)
        self.command = re.compile(_glob(m.group(1)) + r"\Z")
        self.resource = m.group(2)
        if self.resource is not None and not self.resource.strip():
            raise GrantsError(f"rule {text!r}: empty resource")
        self._rx = re.compile(_glob(self.resource) + r"\Z") if self.resource is not None else None
        if self.when is not None:   # (never the condition's text: a denial is shown to the caller)
            self.text += " (with a condition)"

    def applies(self, kind, ctx):
        """A rule's condition, fail-closed: an allow rule applies only on exactly true; an ask or deny rule unless
        exactly false (Unknown, Err, or not a bool: it applies)."""
        if self.when is None:
            return True
        from . import fns
        got = fns.run(self.when, ctx, fuel=fns.FUEL_CONDITION)
        if kind == "allow":
            return got is True
        return got is not False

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

    def matches_tree(self, name, path, caller, kind):
        """For a tree resource (TREE: a folder and everything below it): an ask or deny rule covers it when it could
        match the folder or anything below; an allow rule only when it matches the folder and everything below."""
        if not self.command.match(name):
            return False
        if self.resource is None:
            return True
        pat = self.resource
        if pat == "self" or pat.startswith("self/"):
            if not caller.session:
                return False
            pat = caller.session + pat[4:]
        if not (isinstance(path, str) and re.match(_glob(pat) + r"\Z", path)):
            return kind != "allow" and bool(_glob_after(pat, path.rstrip("/") + "/"))
        return kind != "allow" or any(_glob_rest(pat, i) for i in _glob_after(pat, path.rstrip("/") + "/"))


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
        for i, r in enumerate(out[k]):
            if r.when is not None:
                r.text = r.text.replace(" (with a condition)", f" (with a condition: {where}.{k}[{i}])")
    d = obj.get("defaults", True)
    if not isinstance(d, bool):
        raise GrantsError(f"{where}.defaults: true or false")
    return out, d


_defaults = []


def defaults():
    """The built-in defaults, parsed once (their conditions are compiled)."""
    if not _defaults:
        _defaults.append(parse(DEFAULTS, "defaults")[0])
    return _defaults[0]


class Narrow:
    """A session's own grants (given when it was started): they only ever narrow what the other sources allow. Its
    rules decide among themselves (deny > ask > allow); what none matches is allowed, or with "defaults": false
    denied; the result counts only where it is stricter than the others'."""

    def __init__(self, rules, defaults_):
        self.rules, self.defaults = rules, defaults_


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


def unreadable(e):
    """What a refusal says when grants.json can't be read: the error (a JSON one has its line and column) and the
    way out, since every caller but you (the terminal included) is refused until it is fixed."""
    shown = path().replace(os.path.expanduser("~"), "~", 1)
    return (f"the grants can't be read, so nothing but the phone may act until they are fixed: {e}. Fix {shown}; "
            "the phone still works, and as a last resort tmux kill-session -t =grovy-NAME stops a session")


def problem():
    """Why grants.json can't be read, as unreadable() says it; None when it can (or there is none). For the phone."""
    try:
        load_file()
    except GrantsError as e:
        return unreadable(e)
    return None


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
        except RecursionError:   # nested past what the parser can follow: unreadable, so closed, never a crash
            raise GrantsError(f"{p}: nested too deeply") from None
        if not isinstance(raw, dict):
            raise GrantsError(f"{p}: an object")
        val = {"all": parse(raw, "grants.json"), "sessions": {}}
        per = raw.get("sessions", {})
        if not isinstance(per, dict):
            raise GrantsError("grants.json.sessions: an object of session name -> rules")
        for name, obj in per.items():
            val["sessions"][name] = parse(obj, f"grants.json.sessions.{name}")
        val["peers"] = {}
        per = raw.get("peers", {})   # callers another machine forwards: "HUB" or "HUB/PRINCIPAL" (grovylib/peercmds.py)
        if not isinstance(per, dict):
            raise GrantsError("grants.json.peers: an object of HUB or HUB/PRINCIPAL -> rules")
        for name, obj in per.items():
            val["peers"][name] = parse(obj, f"grants.json.peers.{name}")
    except GrantsError as e:
        old = _cache["key"]
        _cache.update(key=key, val=e)
        _changed(old)
        raise
    old = _cache["key"]
    _cache.update(key=key, val=val)
    _changed(old)
    return val


_declared = {}


def declared(name, mode):
    """The built-in default ask of a command defined with other_session=MODE (OTHER_SESSION_ASKS), parsed once."""
    key = (name, mode)
    if key not in _declared:
        _declared[key] = parse({"ask": [{"rule": name, "when": OTHER_SESSION_ASKS[mode]}]}, "defaults")[0]
    return _declared[key]


def sources(caller, own=None, names=(), also=None):
    """The rule sets that apply to `caller` (not the user), most general first; the built-in defaults first unless a
    source drops them. `own`: the session's own grants from sessions.json (dict) or None; `names`: the session's
    name and its old ones (a section under an old name follows the rename); `also`: more built-in defaults, for this
    command (declared), kept and dropped with them. Raises GrantsError."""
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
        if caller.principal.startswith("peer:"):   # forwarded by a hub: its section, then the caller's own
            fwd = caller.principal[len("peer:"):]
            # HUB, then the caller's own id (a rule's: rule:ID@CREATOR, and rule:ID; its creator's section is
            # decided as a second caller by registry.decide, the stricter of the two winning)
            for n in dict.fromkeys((fwd.partition("/")[0], fwd, fwd.partition("@")[0])):
                if n in f.get("peers", {}):
                    rules, d = f["peers"][n]
                    sets.append(rules)
                    keep = keep and d
    if keep:
        sets.insert(0, defaults())
        if also is not None:
            sets.insert(1, also)
    # last, and only narrowing: never re-allows what the sources above deny or ask about. A list is several layers,
    # each narrowing (a session started by another carries its starter's own grants too: never more than it had)
    for i, layer in enumerate(own if isinstance(own, list) else [] if own is None else [own]):
        rules, d = parse(layer, f"the grants of session {caller.session}" + (f" [{i}]" if isinstance(own, list) else ""))
        sets.append(Narrow(rules, d))
    return sets


def raw_sections():
    """grants.json's "sessions" as written ({name: rules object}); {} without a file. Raises GrantsError when it can't
    be read or holds a bad rule (callers fail closed)."""
    load_file()   # (checks every rule)
    import json
    try:
        with open(path()) as f:
            raw = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise GrantsError(f"{path()}: {e}")
    per = raw.get("sessions", {}) if isinstance(raw, dict) else None
    if not isinstance(per, dict):
        raise GrantsError("grants.json.sessions: an object of session name -> rules")
    return per


def layers(*gs):
    """Own grants (each None, a dict, or a list of them) as one value for sessions.json: None, a dict, or a list of
    layers that each narrow (grants.sources)."""
    out = []
    for g in gs:
        out += [x for x in (g if isinstance(g, list) else [g]) if x]
    return None if not out else out[0] if len(out) == 1 else out


def condition_input(caller, name, resources, args=None, value_names=None, now=None, by=None):
    """What a rule's `when` sees (CONDITION_INPUT). args None: not known here (an Unknown). `by`: each resource's
    starter (a list parallel to `resources`, or a callable giving it; None: all null)."""
    import time
    by = by() if callable(by) else by
    by = by if isinstance(by, list) and len(by) == len(resources) else [None] * len(resources)
    return {"caller": {"principal": caller.principal, "session": caller.session,
                       "rule": getattr(caller, "via_rule", None)},   # a rule acting on its creator's authority: which
            "command": name,
            "args": args if isinstance(args, dict) else {"$unknown": {"reason": "the arguments aren't known here"}},
            "resource": value_names[0] if value_names else None,
            "resources": [{"type": t, "value": names[0] if names else "", "by": b if isinstance(b, str) else None}
                          for (t, names), b in zip(resources, by)],
            "now": time.time() if now is None else now}


def decide_one(sets, name, value_names, caller, ctx=None, tree=False, closed=False):
    """One resource (or none: value_names None): "deny" | "ask" | "allow", and the rule that decided it. `ctx`:
    the condition input without its `resource` (condition_input), for rules that carry a `when`. `tree`: the
    resource is a folder and everything below it (TREE). `closed`: the built-in defaults' allow rules don't cover
    it (a non-public network address: restricted())."""
    def hit(r, kind):
        if tree and value_names:
            return r.matches_tree(name, value_names[0], caller, kind)
        return r.matches(name, value_names, caller)

    def first(rule_sets):
        for kind in ("deny", "ask", "allow"):
            for rules in rule_sets:
                if closed and kind == "allow" and _defaults and rules is _defaults[0]:
                    continue
                for r in rules[kind]:
                    if hit(r, kind) and (
                            r.when is None or r.applies(kind, dict(ctx or {}, resource=value_names[0] if value_names
                                                                   else None))):
                        return kind, r.text
        return None
    rank = {"allow": 0, "ask": 1, "deny": 2}
    got = first([x for x in sets if not isinstance(x, Narrow)]) or ("deny", None)
    for n in (x for x in sets if isinstance(x, Narrow)):
        mine = first([n.rules]) or ("allow" if n.defaults else "deny", None)
        if rank[mine[0]] > rank[got[0]]:
            got = mine
    return got


def names_noun(rule, name):
    """Whether `rule` names command `name` by its noun or itself (`exec.new`, `exec.*`), not as one of every
    command (`*`, `*.new`): an explicit allow (FULL_POWER)."""
    noun = rule.pattern.split(".")[0]
    return not any(c in noun for c in "*?") and noun == name.split(".")[0] and bool(rule.command.match(name))


def explicit(rule_sets, name, resources, caller, args=None, by=None):
    """Whether, for every resource (resources: [(type, [names])], as decide; or none), an allow rule of `rule_sets`
    ({kind: [Rule]}) that names the command explicitly (names_noun) covers it, its condition exactly true."""
    allows = [r for rules in rule_sets for r in rules["allow"] if names_noun(r, name)]
    if not allows:
        return False
    ctx = condition_input(caller, name, resources, args, by=by) if any(r.when is not None for r in allows) else None
    for t, names in (resources or [(None, None)]):
        def hit(r):
            if t == TREE and names:
                ok = r.matches_tree(name, names[0], caller, "allow")
            else:
                ok = r.matches(name, names, caller)
            return ok and r.applies("allow", dict(ctx or {}, resource=names[0] if names else None))
        if not any(hit(r) for r in allows):
            return False
    return True


def own_sets(own, names):
    """(narrowed, user_sets): whether one session has rules of its own (grants.json sections under its names, grants
    it was started with: `own`, sessions.json), and those of them the user gave, as [{kind: [Rule]}]. A layer a
    session wrote when it started this one (`by_session`, routecmds.session_new) narrows it but is never the user's:
    a narrowed session could otherwise start a child and allow it what it hasn't. Raises GrantsError."""
    out, narrowed = [], False
    f = load_file()
    if f is not None:
        out += [f["sessions"][n][0] for n in dict.fromkeys(n for n in names if n) if n in f["sessions"]]
    narrowed = bool(out)
    for i, layer in enumerate(own if isinstance(own, list) else [] if own is None else [own]):
        rules = parse(layer, f"the session's own grants [{i}]")[0]
        narrowed = True
        if not (isinstance(layer, dict) and "by_session" in layer):
            out.append(rules)
    return narrowed, out


def file_sets(names):
    """Every rule set of grants.json that applies to a session of these names (its top level, its sections)."""
    f = load_file()
    if f is None:
        return []
    return [f["all"][0]] + [f["sessions"][n][0] for n in dict.fromkeys(n for n in names if n) if n in f["sessions"]]


def decide(sets, name, resources, caller, args=None, by=None):
    """resources: [(type, [names it may be matched by])]. Returns (decision, why). `args`: the call's arguments, for
    conditions (None: not known); `by`: each resource's starter, for conditions (condition_input)."""
    ctx = condition_input(caller, name, resources, args, by=by) if any(
        r.when is not None for x in sets for rules in [x.rules if isinstance(x, Narrow) else x]
        for k in KINDS for r in rules[k]) else None
    if not resources:
        d, rule = decide_one(sets, name, None, caller, ctx)
        return d, (f"rule {rule}" if rule else "no rule allows it")
    worst, why = "allow", []
    rank = {"allow": 0, "ask": 1, "deny": 2}
    for t, names in resources:
        d, rule = decide_one(sets, name, names, caller, ctx, tree=t == TREE, closed=restricted(t, names, caller))
        label = (names[0] + "/**" if t == TREE else names[0]) if names else "?"
        if rank[d] > rank[worst]:
            worst, why = d, []
        if d == worst:
            why.append(f"{label}: " + (f"rule {rule}" if rule else "no rule allows it" + (
                " (a non-public address: the built-in defaults don't allow it; a rule in grants.json can)"
                if restricted(t, names, caller) else "")))
    return worst, "; ".join(why)
