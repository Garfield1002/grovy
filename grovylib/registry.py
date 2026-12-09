"""The command registry and dispatcher: every action grovy can take, named, typed and documented (docs/commands.md).

A command is `noun.verb` (`session.stop`), defined once with a JSON Schema for its arguments (grovylib/schema.py)
and called the same way from everywhere: HTTP (`POST /api/cmd/NAME`), the socket (`{"type": "cmd"}`), the CLI
(`grovy session stop t1`, `grovy call NAME '{json}'`), Python (`grovy.call`) and the page (`grovy.call`). The
frontends only format what a command returns; they never own its logic.

    reg.define("session.stop", fn, args={...}, doc="...", destructive=True)
    reg.call(store, "session.stop", {"session": "t1"}, Caller.user())   -> result, or raises CmdError

`fn(call)` gets a `Call` (call.args validated with defaults filled, call.caller, call.store) and returns a JSON
value or raises CmdError. Domain types (`{"$ref": "grovy:session"}`) resolve and validate references to things
grovy knows, so every command checks a session name the same way, and later route `pc:` names and scope grants.

Who may call what (phase 2): the transport works out the Caller from the credential (HTTP login cookie: the user; a
session's own socket: that session; the shared socket: grovylib/identity.py), and `decide()` applies the grants
(grovylib/grants.py): the user may run everything; anyone else nothing user_only or in grants.NEVER, and the rest as
the grants say. An "ask" holds the call while the user decides on the phone (Store.ask_open, grovylib/asks.py).
"""
import difflib
import json
import re
import threading

from . import core, grants, schema

NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}(\.[a-z][a-z0-9_-]{0,31}){1,3}")
# The approved verbs (docs/commands.md, "Naming"): a core command with another verb fails a test; a plugin's loads
# with a warning. `open` is for page-only commands. `find`: everything below something, a page at a time (files.find).
VERBS = ("list", "get", "new", "remove", "set", "rename", "start", "stop", "restart", "resume", "send", "answer",
         "cancel", "finish", "open", "find")
# Error codes, what HTTP status each is sent with, and the CLI's exit code for it.
ERRORS = {"invalid": (400, 2), "not_found": (404, 3), "denied": (403, 4), "conflict": (409, 5),
          "unavailable": (503, 6), "failed": (500, 1),
          "gone": (410, 7)}   # (gone: a stream's bytes before what it still keeps; data.earliest says where to read)
ASK_ROUNDS = 3   # an ask whose subject changed before it could run is asked again this many times in all
# The Store's (code, result) convention, as error codes.
STATUS_CODE = {400: "invalid", 413: "invalid", 404: "not_found", 403: "denied", 409: "conflict", 503: "unavailable"}


class CmdError(Exception):
    """A command's failure: one of ERRORS' codes, a message a person (or a model) can act on, optional data."""

    def __init__(self, code, message, data=None):
        if code not in ERRORS:
            code, message = "failed", f"{message} (unknown error code {code!r})"
        super().__init__(message)
        self.code, self.message, self.data = code, str(message), data

    def to_json(self):
        e = {"code": self.code, "message": self.message}
        if self.data is not None:
            e["data"] = self.data
        return {"error": e}

    @property
    def http_status(self):
        return ERRORS[self.code][0]

    @property
    def exit_code(self):
        return ERRORS[self.code][1]


def unwrap(code, res):
    """A Store method's (status, result) as a command result, or the matching CmdError."""
    if code == 200:
        return res
    raise CmdError(STATUS_CODE.get(code, "failed"), res if isinstance(res, str) else json.dumps(res))


class Caller:
    """Who is calling. `principal` is "user", "session" (`session` says which), or "local" (a process on the shared
    socket that is surely not the user but can't be tied to a session; later "plugin:NAME", "peer:NAME"). Worked
    out by the transport from what the caller presented, never from what it claims. `claimed` is a session name
    the caller gave about itself (GROVY_SESSION on the shared socket): only what `self` means for a caller
    with no session of its own, never who it is (grants never read it). `cwd` where a CLI call ran; `via` the
    transport; `wait` how long (s) the caller can wait for an ask, `conn` its socket (to notice it leaving)."""

    def __init__(self, principal, session=None, cwd=None, claimed=None, via=None, note=None, wait=None, conn=None,
                 rule=None, creator=None, cause=None):
        self.principal, self.session, self.cwd = principal, session, cwd
        self.claimed, self.via, self.note, self.wait, self.conn = claimed, via, note, wait, conn
        # A rule's actions (grovylib/rules.py) run as principal "rule:ID" (`rule` = ID) on its `creator`'s current
        # authority, never more; `cause` is the causation chain they carry (loop bounds).
        self.rule, self.creator, self.cause = rule, creator, cause
        # time.monotonic() by which the caller needs its answer, if it is sooner than the usual (a search provider's
        # budget): a plugin's call.deadline comes forward to it, so a walk (files.find) ends its page in time
        self.deadline = None

    @classmethod
    def for_rule(cls, rid, creator, cause=None):
        return cls("rule:" + rid, rule=rid, creator=creator, cause=cause, via="rule")

    @classmethod
    def user(cls):
        return cls("user")

    @property
    def is_user(self):
        return self.principal == "user"

    @property
    def self_name(self):
        """What `self` names: the caller's session, else (an unidentified caller) the session it says it is in."""
        if self.rule is not None:
            return self.creator.self_name if self.creator is not None else None
        return self.session or (self.claimed if self.principal == "local" else None)

    def describe(self):
        """For the phone: who is asking."""
        if self.principal == "session":
            return f"session {self.session}"
        if self.rule is not None:
            return f"rule {self.rule}" + (f" (made by {self.creator.describe()})" if self.creator is not None else "")
        if self.principal == "local":
            return "a program on this computer" + (f" (it says it is in session {self.claimed})" if self.claimed else "")
        return self.principal


class Call:
    """What a command's function gets."""

    def __init__(self, store, name, args, caller):
        self.store, self.name, self.args, self.caller = store, name, args, caller
        self.resources = []   # (domain type, value) pairs the arguments named, once resolved
        self.bound = {}       # version key -> the version an approved ask showed: the call runs only on that
        self.grant_names = {}   # (type, value) -> the names a grant may match it by, when resolved on another machine

    def bound_version(self, key):
        """The version of `key` the user's OK was given on (an ask), or None: pass it as if_version to check it in
        the critical section that makes the change."""
        return self.bound.get(key)


class Command:
    def __init__(self, name, fn, args=None, doc="", returns=None, read=False, destructive=False, user_only=False,
                 columns=None, positional=None, files=None, owner="grovy", handles=False, depends=None, caller_independent=False,
                 volatile=None, every=0, user_only_args=None, other_session=None, search=None,
                 full_power=False, rest=False):
        self.name, self.fn, self.doc, self.owner = name, fn, doc, owner
        # it has the user's full power (exec.new: any program): grants.FULL_POWER's limits on top of the grants
        self.full_power = bool(full_power)
        # a search provider (grovylib/search.py): search.find calls it as its own caller; None if it isn't one
        self.search = search_spec(name, search, not destructive and not handles)
        # what it names of another session asks you first by default (grants.OTHER_SESSION_ASKS): "ask" (anyone outside
        # that session, like typing into it) or "ask_sessions" (only another session, like stopping it); None: no ask
        if other_session not in (None, *grants.OTHER_SESSION_ASKS):
            raise ValueError(f"{name}: other_session is one of {', '.join(grants.OTHER_SESSION_ASKS)}")
        self.other_session = other_session
        # arguments only the user may give (prompt.send's force: "type anyway"): anyone else giving one is refused
        # before any grant is looked at or any ask is made
        self.user_only_args = list(user_only_args or [])
        self.args = args if args is not None else {}
        self.returns = returns
        self.read, self.destructive, self.user_only = bool(read), bool(destructive), bool(user_only)
        self.columns = list(columns or [])
        self.files = list(files or [])
        self.handles = bool(handles)   # it makes a handle (stream.new): its grant must allow, never ask   # text arguments the CLI may read from a file (--html @page.html)
        # Read commands: the invalidation keys a watch over it is recomputed on ("session:{session}", formatted with
        # the resolved arguments; or a function of them), and whether its result is the same whoever asks (then
        # one computation serves every watcher). grovylib/objects.py.
        self.depends = depends if callable(depends) else list(depends or [])
        self.caller_independent = bool(caller_independent)
        self.volatile = list(volatile or [])   # top-level result fields that aren't state (a clock): not a change
        self.every = float(every or 0)   # a watch over it is recomputed at most every this many seconds (a costly read)
        # The CLI's positional arguments, in order (default: the required ones, in the order the schema lists them).
        props = self.args.get("properties") or {}
        req = self.args.get("required") or []
        self.positional = list(positional) if positional is not None else [k for k in props if k in req]
        # the CLI's last positional (a list of text) takes the rest of the line as it is, options included
        # (exec.new's argv: `grovy exec new grep -n x`); every other list stops at an option (cmdcli.parse_args)
        self.rest = bool(rest)
        if self.rest and not (self.positional and (props.get(self.positional[-1]) or {}).get("type") == "array"):
            raise ValueError(f"{name}: rest is for a last positional that is a list")

    @property
    def verb(self):
        return self.name.rsplit(".", 1)[1]

    def describe(self):
        """What `GET /api/cmd/NAME`, `grovy help NAME` and agents see."""
        d = {"name": self.name, "doc": self.doc, "args": self.args, "positional": self.positional,
             "read": self.read, "destructive": self.destructive, "user_only": self.user_only, "owner": self.owner}
        if self.read:
            d["caller_independent"] = self.caller_independent
        if self.returns is not None:
            d["returns"] = self.returns
        if self.columns:
            d["columns"] = self.columns
        if self.files:
            d["files"] = self.files
        if self.user_only_args:
            d["user_only_args"] = self.user_only_args
        if self.other_session:
            d["other_session"] = self.other_session
        if self.full_power:
            d["full_power"] = True
        if self.rest:
            d["rest"] = True
        if self.search is not None:
            d["search"] = {"kinds": list(self.search["kinds"]), "budget": self.search["budget"]}
        return d


SEARCH_KEYS = {"kinds", "args", "hits", "budget"}
SEARCH_BUDGET = 5.0      # seconds a search provider gets by default (search.find, grovylib/search.py)
SEARCH_BUDGET_MAX = 20.0
KIND_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")


def search_spec(name, spec, looks):
    """A command's `search` declaration (docs/DESIGN.md, "Search"), normalized: None (it isn't a search provider) or
    {kinds, args, hits, budget}. True is the native form: the command takes {query, limit} and answers {hits, more}
    (or a list of hits); its kind is its noun. A dict may give kinds (a list, or one string), args(q) -> the
    command's arguments for the query q (None: nothing to ask it this time), hits(result, q) -> its hits (a list, or
    {hits, more}), and budget (seconds it gets)."""
    if spec is None or spec is False:
        return None
    if not looks:
        raise ValueError(f"{name}: a search provider only looks (not destructive, no handles)")
    if spec is True:
        spec = {}
    if not isinstance(spec, dict) or set(spec) - SEARCH_KEYS:
        raise ValueError(f"{name}: search is True or a dict of {', '.join(sorted(SEARCH_KEYS))}")
    kinds = spec.get("kinds", [name.split(".")[0]])
    kinds = [kinds] if isinstance(kinds, str) else kinds
    if not isinstance(kinds, (list, tuple)) or not kinds or not all(isinstance(k, str) and KIND_RE.fullmatch(k)
                                                                    for k in kinds):
        raise ValueError(f"{name}: search kinds are lowercase names, e.g. ['file']")
    for k in ("args", "hits"):
        if spec.get(k) is not None and not callable(spec[k]):
            raise ValueError(f"{name}: search {k} is a function")
    budget = spec.get("budget", SEARCH_BUDGET)
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not 0 < budget <= SEARCH_BUDGET_MAX:
        raise ValueError(f"{name}: search budget is seconds (more than 0, at most {SEARCH_BUDGET_MAX:g})")
    return {"kinds": list(dict.fromkeys(kinds)), "args": spec.get("args"), "hits": spec.get("hits"),
            "budget": float(budget)}


class DomainType:
    """A reference to something grovy knows (`grovy:session`): its own schema, and resolve(value, call) returning
    the canonical value or raising CmdError (not_found for a name that doesn't exist). complete(prefix, call)
    lists candidates for pickers and tab completion."""

    def __init__(self, name, schema_=None, resolve=None, complete=None, doc="", grant_names=None, version_key=None):
        self.name, self.doc = name, doc
        # "session:{}": the objects.py key whose version moves (under Store.lock) when the thing named changes; an
        # ask's consent is bound to it (docs/commands.md: consent is bound to what was shown)
        self.version_key = version_key
        # ident(value) -> a stable id of the thing named now (a session's sessions.json `created`), or None: an
        # ask's OK names that one thing, never another that took its name since
        self.ident = None
        # the command that lists these (taskmgr.process.list): completion for anyone but the user only where it is
        # allowed (peercmds.listing_for)
        self.listed_by = None
        # also(value, call) -> more (domain type, canonical value) resources the call names through this one (a
        # queued prompt names its session), so grants and asks see them too
        self.also = None
        self.schema = schema_ or {"type": "string"}
        self.resolve, self.complete = resolve, complete
        # grant_names(value, call) -> the strings a grant rule's resource may match (default: the canonical value)
        self.grant_names = grant_names


def _own_grants(session):
    """(a session's own grants from sessions.json or None, [its name and the old names it had]): grants.json
    sections under an old name keep applying after a rename."""
    from . import sessions   # here: the registry is imported by the hook chain's modules' tests, not by hooks
    try:
        reg = sessions.registry()
        name = sessions.canonical_name(reg, session)
        e = reg.get(name) or {}
    except (OSError, ValueError):
        return {"defaults": False}, [session]   # can't tell: nothing beyond what the other sources allow
    return e.get("grants"), [name, session] + [a for a in (e.get("aliases") or []) if isinstance(a, str)]


def _started_by(resources):
    """Each resource's `by` for grant conditions (grants.CONDITION_INPUT): for this machine's session, the current name
    of the session that started it (sessions.json `starter`, recorded by session.new), but only while that is still
    the same session (its `created`: one forgotten and made again under the name is another); else None."""
    from . import sessions
    out = [None] * len(resources)
    if not any(ref == "grovy:session" and isinstance(v, str) and ":" not in v for ref, v in resources):
        return out
    try:
        reg = sessions.registry()
    except (OSError, ValueError):
        return out   # can't tell: nobody started it (asks)
    for i, (ref, v) in enumerate(resources):
        if ref != "grovy:session" or not isinstance(v, str) or ":" in v:
            continue   # (another machine's: its starter isn't known here)
        e = reg.get(sessions.canonical_name(reg, v))
        st = e.get("starter") if isinstance(e, dict) else None
        if not isinstance(st, dict) or not isinstance(st.get("session"), str) or st.get("created") is None:
            continue
        cur = sessions.canonical_name(reg, st["session"])
        ce = reg.get(cur)
        if isinstance(ce, dict) and ce.get("created") == st["created"]:
            out[i] = cur
    return out


def contained(caller):
    """Why `caller` may run inside a container or sandbox of its own, or None when it surely doesn't: for what would
    escape one (starting a process on this machine, on grovyd's side of it: exec.new). Never a guess.

    None for you, `local` and a plugin. `local` is any process outside every pane: a program a contained session
    started proves nothing (identity.py), but nothing at grovy's side tells it from your terminal; don't hand a
    contained session a way to start programs outside it (exec is refused to it, and so to what it starts). None for
    a session of this machine whose sessions.json entry names no launcher, isn't being (re)started (`starting`: its
    entry is written after tmux starts it), wasn't started by a contained session (its `starter`, followed back, or
    the reason recorded when it was started), while sessions start without a GROVY_CLAUDE wrapper (read from grovyd's
    own environment: a wrapper given only to some sessions some other way isn't seen). A reason for anyone else: a
    session in a launcher, one grovy can't look up, one started by a session that was contained or that grovy can't
    tell about any more, another machine's session (its hub doesn't say), a rule whose creator is gone. A rule is its
    creator. Cheap (it reads sessions.json); never raises."""
    try:
        return _contained(caller)
    except Exception as e:   # (a sessions.json entry of an unexpected shape): can't tell
        return f"whether this caller runs in a container can't be told ({type(e).__name__})"


def _contained(caller):
    seen = 0
    while isinstance(caller, Caller) and getattr(caller, "rule", None) is not None and seen < 8:
        caller, seen = caller.creator, seen + 1
    if not isinstance(caller, Caller) or getattr(caller, "rule", None) is not None:
        return "who this acts for can't be told (a rule whose creator is gone)"
    p = str(caller.principal)
    if caller.is_user or p == "local" or p.startswith("plugin:"):
        return None
    if p.startswith("peer:"):   # HUB/PRINCIPAL, a rule's ending @ITS-CREATOR's
        who = p.partition("/")[2]
        who = who.rpartition("@")[2] if who.startswith("rule:") else who
        if who in ("local", "unknown") or who.startswith("plugin:"):
            return None if who != "unknown" else "who this acts for on the other machine can't be told"
        return (f"{p[len('peer:'):]} is a session on another machine: whether it runs in a container there "
                "isn't something its machine tells this one")
    if p != "session" or not caller.session:
        return f"whether {caller.describe()} runs in a container can't be told"
    from . import sessions
    try:
        reg = sessions.registry()
    except (OSError, ValueError) as ex:
        return f"sessions.json can't be read ({ex}): whether session {caller.session} runs in a container can't be told"
    if core.env("CLAUDE") is not None:
        return (f"sessions start through GROVY_CLAUDE ({core.env('CLAUDE')[:80]}), a wrapper grovy can't see into: "
                f"whether session {caller.session} runs in a container can't be told")
    name, chain = caller.session, set()
    while True:
        cur = sessions.canonical_name(reg, name)
        e = reg.get(cur)
        via = "" if name == caller.session else f" (it was started by session {name}, and so on back)"
        if not isinstance(e, dict):
            return f"session {name} isn't in sessions.json: whether it runs in a container can't be told{via}"
        if e.get("starting"):
            return f"session {name} is being started: what it runs in isn't recorded yet (try again in a moment){via}"
        lch = e.get("launcher")
        if lch:
            lname = lch.get("name") if isinstance(lch, dict) else None
            return (f"session {name} runs in a container (launcher {lname or '?'}): what it starts here would run "
                    f"outside it{via}")
        st = e.get("starter")
        if st is None:
            return None
        if isinstance(st, dict) and isinstance(st.get("contained"), str):
            return (f"session {cur} was started by session {st.get('session')}, which may run in a container "
                    f"({st['contained'][:200]})")
        if isinstance(st, dict) and st.get("contained") is False:
            return None   # its starter surely didn't, when it started this one
        chain.add(cur)
        sname = st.get("session") if isinstance(st, dict) else None
        if not isinstance(sname, str):
            return f"session {cur}'s starter can't be read: whether it runs in a container can't be told"
        se = reg.get(sessions.canonical_name(reg, sname))
        if not isinstance(se, dict) or se.get("created") != st.get("created"):
            return (f"session {cur} was started by session {sname}, which is gone: whether that one ran in a "
                    "container can't be told")
        if sessions.canonical_name(reg, sname) in chain or len(chain) > 32:
            return None   # (a loop of starters: each was checked already)
        name = sname


class Registry:
    def __init__(self):
        self.lock = threading.Lock()
        self.commands = {}
        self.types = {}
        self.on_change = None   # called (outside the lock) when commands come or go: command.list's watchers

    # ------------------------------------------------------------ definitions
    def define(self, name, fn, args=None, **meta):
        """Add a command. Raises ValueError for a bad name, a schema outside the subset, or a name taken."""
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise ValueError(f"command name {name!r}: lowercase noun.verb, e.g. session.stop")
        if not callable(fn):
            raise ValueError(f"{name}: needs a function")
        args = {"type": "object", "properties": {}, "additionalProperties": False} if args is None else args
        if not isinstance(args, dict) or args.get("type") != "object":
            raise ValueError(f"{name}: args is an object schema")
        schema.check_schema(args, f"{name}.args")
        if meta.get("returns") is not None:
            schema.check_schema(meta["returns"], f"{name}.returns")
        cmd = Command(name, fn, args, **meta)
        props = args.get("properties") or {}
        for p in cmd.positional + cmd.files:
            if p not in props:
                raise ValueError(f"{name}: {p!r} is not an argument")
        if cmd.search is not None and cmd.search["args"] is None and "query" not in props:
            raise ValueError(f"{name}: a search provider without args(q) takes a `query` argument")
        with self.lock:
            if name in self.commands:
                raise ValueError(f"{name}: already defined")
            self.commands[name] = cmd
        self._defs_changed()
        return cmd

    def _defs_changed(self):
        if self.on_change is not None:
            self.on_change()

    def type(self, name, schema_=None, resolve=None, complete=None, doc="", grant_names=None, version_key=None,
             owner="grovy"):
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*:[a-z][a-z0-9_-]*", name):
            raise ValueError(f"domain type {name!r}: owner:name, e.g. grovy:session")
        if schema_ is not None:
            schema.check_schema(schema_, name)
        with self.lock:
            if name in self.types:
                raise ValueError(f"{name}: already defined")
            self.types[name] = DomainType(name, schema_, resolve, complete, doc, grant_names, version_key)
            self.types[name].owner = owner

    def remove_owner(self, owner):
        """Drop every command a plugin defined (owner "plugin:NAME") and its domain types (NAME:...): the plugin
        unloading. Only ever a plugin's: grovy's own commands are never removed."""
        if not isinstance(owner, str) or not owner.startswith("plugin:") or len(owner) <= len("plugin:"):
            raise ValueError(f"remove_owner: only a plugin's commands are removed, not {owner!r}")
        name = owner[len("plugin:"):]
        with self.lock:
            for k in [k for k, c in self.commands.items() if c.owner == owner]:
                del self.commands[k]
            for k in [k for k, t in self.types.items() if getattr(t, "owner", None) == owner]:
                del self.types[k]
        self._defs_changed()

    def get(self, name):
        with self.lock:
            return self.commands.get(name)

    # ------------------------------------------------------------ authorization
    def decide(self, store, caller, name, resources, call=None):
        """(decision, why): whether `caller` may run command `name` on `resources` (a list of (domain type,
        canonical value) pairs, from the call's domain-type arguments): "allow", "ask" or "deny"."""
        if caller.is_user:
            return "allow", "you"
        if caller.principal == "grovy":   # grovy itself (a shared watch's recompute): each watcher is checked on its own
            return "allow", "grovy"
        cmd = self.get(name)
        if (cmd is not None and cmd.user_only) or name in grants.NEVER:
            return "deny", f"{name} is yours alone: it can only be run from the phone"
        from . import protect   # grovy's own folders: nobody else's, whatever the grants say (like NEVER)
        why = protect.refuse(resources)
        if why:
            return "deny", why
        if caller.principal.startswith("peer:"):   # forwarded by another machine (grovylib/peercmds.py)
            if name in grants.NOT_FORWARDED:
                return "deny", f"{name} can't be called from another machine (it would act here later on its behalf)"
            if cmd is not None and cmd.full_power:   # (grants.FULL_POWER)
                return "deny", (f"{name} can't be called from another machine but by you: it has your full power "
                                "here, past what this machine's grants say")
            fwd = caller.principal[len("peer:"):]
            if "@" in fwd and not getattr(caller, "peer_view", False):   # a rule: its own grants and its creator's
                hub, _, rest = fwd.partition("/")
                as_rule = Caller(caller.principal, via="peer")
                as_rule.peer_view = True
                as_creator = Caller(f"peer:{hub}/{rest.partition('@')[2]}", via="peer")
                as_creator.peer_view = True
                worst = ("allow", "")
                rank = {"allow": 0, "ask": 1, "deny": 2}
                for c, who in ((as_rule, "the rule"), (as_creator, "its creator")):
                    d, why = self.decide(store, c, name, resources, call)
                    if rank[d] > rank[worst[0]]:
                        worst = (d, f"{who}: {why}")
                return worst if worst[0] != "allow" else ("allow", why)
        if caller.rule is not None:   # a rule: its creator's current authority, never more (and never user-only)
            c = caller.creator
            if c is None or c.rule is not None:
                return "deny", "a rule without a creator can't do anything"
            rs = getattr(store, "rules", None)   # (its handles too: only while it exists and isn't disabled)
            if rs is None or not rs.authority_ok(caller.rule):
                return "deny", f"rule {caller.rule} is gone or disabled"
            if c.is_user:
                return "allow", f"rule {caller.rule}, made by you"
            as_creator = Caller(c.principal, c.session, c.cwd, c.claimed)
            as_creator.via_rule = caller.rule   # what a grant condition sees as caller.rule
            d, why = self.decide(store, as_creator, name, resources, call)
            return d, f"rule {caller.rule}, on the authority of {c.describe()}: {why}"
        own, names = None, [caller.session] if caller.principal == "session" and caller.session else []
        if names and store is not None:
            own, names = _own_grants(caller.session)
        session_names = names
        try:
            sets = grants.sources(caller, own, names, also=grants.declared(name, cmd.other_session)
                                  if cmd is not None and cmd.other_session else None)
        except grants.GrantsError as e:
            return "deny", grants.unreadable(e)
        named = []
        pre = getattr(call, "grant_names", None) or {}   # resolved elsewhere: another machine's (peercmds.resolve)
        for ref, value in resources:
            t = self.types.get(ref)
            names = [value]
            if (ref, value) in pre:
                names = [value] + list(pre[(ref, value)])
            elif t is not None and t.grant_names is not None and call is not None:
                try:
                    names = [value] + [x for x in t.grant_names(value, call) if isinstance(x, str)]
                except Exception:
                    names = [value]
            named.append((ref, names))
        args = call.args if call is not None else None
        d, why = grants.decide(sets, name, named, caller, args=args, by=lambda: _started_by(resources))
        if d == "allow" and cmd is not None and cmd.full_power and caller.principal == "session":
            return self._full_power(caller, name, named, own, session_names, args, resources, why)
        return d, why

    @staticmethod
    def _full_power(caller, name, named, own, names, args, resources, why):
        """grants.FULL_POWER for a session of this machine (or a rule it made: its creator, via_rule set) the grants
        allow: refused when it is narrowed, unless the grants the user gave it name the command (never a layer a
        session wrote: grants.own_sets); a rule asks, unless grants.json names the command for it."""
        by = lambda: _started_by(resources)   # noqa: E731
        try:
            narrowed, mine = grants.own_sets(own, names) if caller.session else (True, [])
            if narrowed and not grants.explicit(mine, name, named, caller, args, by):
                return "deny", (f"session {caller.session} has grants of its own, which don't name {name} in an allow "
                                f"rule: {name} has your full power (a program can do anything you can), so a narrowed "
                                f"session needs it allowed by name (\"allow\": [\"{name}\"])")
            rule = getattr(caller, "via_rule", None)
            if rule is not None and not grants.explicit(grants.file_sets(names), name, named, caller, args, by):
                return "ask", (f"rule {rule} was made by session {caller.session}, and {name} has your full power: "
                               f"a session's rule may only where grants.json allows {name} by name")
        except grants.GrantsError as e:
            return "deny", grants.unreadable(e)
        return "allow", why

    def authorize(self, store, caller, name, resources, call=None):
        """"allow", "ask" or "deny" (see decide). The one place grants are decided, for calls and (phase 3) for a
        handle's origin on every access."""
        return self.decide(store, caller, name, resources, call)[0]

    def _clear(self, store, caller, name, resources, call, args, ask=True, no_ask=None):
        """Raise unless `caller` may run this call now: deny refuses, ask holds it until the user decides on the
        phone (that one call only), and an approval is checked against the grants again before it runs. ask=False
        (an older socket message, whose client waits a second or two): an ask refuses at once instead."""
        decision, why = self.decide(store, caller, name, resources, call)
        if decision == "allow":
            return
        if decision == "deny":
            raise CmdError("denied", f"{name}: not allowed for {caller.describe()} ({why})")
        if getattr(caller, "rule", None) is not None:   # a rule never asks, whatever path its call took (a plugin...)
            ask, no_ask = False, "and a rule never asks: it needs a grant that allows it"
        if caller.principal.startswith("peer:"):   # another machine's caller: the phone it watches isn't this one's
            ask, no_ask = False, "and a call from another machine can't wait for an OK here: it needs a grant in " \
                                 "this machine's grants.json that allows it"
        if not ask or store is None or not hasattr(store, "ask_open"):
            raise CmdError("denied", f"{name}: needs your OK on the phone ({why}), " + (
                no_ask or f"which this older form can't wait for: use the command (grovy call {name} ..., or "
                          "grovy.call) instead"))
        # Consent is bound to what was shown: the ask records the versions of what it names, and an OK covers
        # those versions only. Changed meanwhile: ask again (a few times), then conflict. The command checks them
        # once more in its own critical section where it can (call.bound_version: page.remove).
        note = None
        for _ in range(ASK_ROUNDS):
            versions = self._versions(store, resources)
            a = store.ask_open(caller, name, args, resources, why, versions=versions, note=note)
            if a is None:
                raise CmdError("denied", f"{name}: needs your OK on the phone, but too many of this caller's calls "
                                         "are already waiting for it")
            told = getattr(caller, "on_ask", None)   # a socket client that reads interim lines (progress: true)
            if told is not None:
                try:
                    told({"id": a["id"], "command": name, "why": str(why)[:500], "note": note})
                except Exception:
                    pass
            answer = store.ask_wait(a)
            if answer != "allow":
                raise CmdError("denied", {"deny": f"{name}: you said no on the phone",
                                          "gone": f"{name}: the caller stopped waiting before you answered",
                                          "restart": f"{name}: grovyd stopped before you answered"}.get(
                    answer, f"{name}: not answered on the phone in time (it asked for your OK; wait longer with "
                            "--timeout, or timeout= in grovy.call)"))
            decision, why = self.decide(store, caller, name, resources, call)
            if decision == "deny":
                raise CmdError("denied", f"{name}: the grants changed while you were asked: not allowed now ({why})")
            changed = self._changed(store, versions)
            if not changed:
                if call is not None:
                    call.bound = dict(versions)
                return
            note = "it changed since you were last asked: " + ", ".join(changed)
        raise CmdError("conflict", f"{name}: what you were asked about kept changing before it could run "
                                   f"({note}): call it again", {"changed": changed})

    def _versions(self, store, resources):
        """{version key: its version now} for what the call names (read under Store.lock), plus {"id:" + key: its
        stable id} for a type that has one."""
        keys, ids = [], {}
        for ref, value in resources:
            t = self.types.get(ref)
            if t is not None and t.version_key and isinstance(value, str):
                k = t.version_key.format(value)
                keys.append(k)
                if t.ident is not None:
                    ids["id:" + k] = (t.ident, value)
        objs = getattr(store, "objects", None)
        if not keys or objs is None:
            return {}
        with store.lock:
            out = {k: objs.version_of(k) for k in keys}
        for k, (fn, value) in ids.items():
            out[k] = self._ident(fn, store, value)
        return out

    @staticmethod
    def _ident(fn, store, value):
        try:
            return fn(store, value)
        except Exception:
            return {"unknown": True}   # can't tell: never equal to anything, so the OK won't carry over

    def _changed(self, store, versions):
        if not versions:
            return []
        out = []
        for k, v in versions.items():
            if k.startswith("id:"):
                t = next((t for t in self.types.values() if t.version_key and t.ident
                          and k[3:].startswith(t.version_key.split("{")[0])), None)
                value = k[3:][len(t.version_key.split("{")[0]):] if t else None
                if t is None or v == {"unknown": True} or self._ident(t.ident, store, value) != v:
                    out.append(k[3:] + " (another one now)")
        with store.lock:
            out += [k for k, v in versions.items() if not k.startswith("id:") and store.objects.check_version(v, k)]
        return out

    def gate(self, store, caller, name, args, ask=False):
        """Grants for an older socket message that does what command `name` does (docs/commands.md: legacy paths
        are not a bypass): resolve and check `args` exactly as `name` would, then the grants. Raises CmdError: the
        command's own error for arguments it would refuse (the older handler never runs on them), denied when the
        grants say no (and, with ask=False, when they say ask)."""
        if caller.is_user:
            return
        cmd = self.get(name)
        if cmd is None:
            raise CmdError("denied", f"{name}: unknown command")
        if (cmd.user_only or name in grants.NEVER):
            raise CmdError("denied", f"{name} is yours alone: it can only be run from the phone")
        c, resources = self._prepare(store, cmd, {} if args is None else args, caller)
        self._clear(store, caller, name, resources, c, c.args, ask=ask)

    def names(self):
        with self.lock:
            return sorted(self.commands)

    def near(self, name, n=3):
        return difflib.get_close_matches(name, self.names(), n=n, cutoff=0.5)

    # ------------------------------------------------------------ calling
    def call(self, store, name, args, caller, info=None, ask=True, no_ask=None, machine=None):
        """Validate and run one command. Returns its JSON result; raises CmdError. `info` (a dict), if given, gets
        the validated arguments ("args") and the resolved resources ("resources"): what a watch keys and re-checks on.
        ask=False (a watch: recomputed again and again, nobody to wait): a grant saying ask refuses at once.
        `machine`, or arguments naming another machine's session or page (pc:t1): run there (grovylib/peercmds.py),
        after this machine's grants."""
        if machine is not None or getattr(store, "peers", None):
            from . import peercmds
            done, res = peercmds.forward(self, store, name, args, caller, machine, ask, no_ask)
            if done:
                return res
        cmd = self.get(name) if isinstance(name, str) else None
        if cmd is None:
            near = self.near(name) if isinstance(name, str) else []
            raise CmdError("not_found", f"no command {name!r}" + (": did you mean " + ", ".join(near) + "?"
                                                                  if near else " (grovy help lists them)"),
                           {"near": near} if near else None)
        if (cmd.user_only or name in grants.NEVER) and not caller.is_user:
            raise CmdError("denied", f"{name} is yours alone: it can only be run from the phone")
        if args is None:
            args = {}
        if cmd.user_only_args and not caller.is_user and isinstance(args, dict):
            given = [k for k in cmd.user_only_args if args.get(k) not in (None, False)]
            if given:
                raise CmdError("denied", f"{name} {given[0]} is yours alone: it can only be given on the phone")
        c, resources = self._prepare(store, cmd, args, caller)
        c.resources = list(resources)   # what a handle the command makes records as its origin (objects.py)
        if info is not None:
            info["args"], info["resources"] = c.args, list(resources)
        if cmd.handles:   # a handle's origin is re-checked on every access, and an OK covers one call: needs allow
            self._clear(store, caller, name, resources, c, c.args, ask=False,
                        no_ask="but it makes a handle that is checked again on every use: it needs a grant that allows it")
        else:
            self._clear(store, caller, name, resources, c, c.args, ask=ask,
                        no_ask=no_ask or "and a watch can't ask: it needs a grant that allows it")
        try:
            res = cmd.fn(c)
        except CmdError:
            raise
        except Exception as e:   # a bug in a command is a failure of that call, never of the transport
            raise CmdError("failed", f"{name} failed: {type(e).__name__}: {e}")
        try:
            json.dumps(res, sort_keys=True)   # (keys that can't be sorted together, 1 and "1", aren't JSON objects)
        except (TypeError, ValueError):
            raise CmdError("failed", f"{name} returned something that isn't JSON")
        return res

    def _prepare(self, store, cmd, args, caller):
        """Validate `args` for `cmd`: (Call with the arguments filled in, [(domain type, canonical value)])."""
        name = cmd.name
        if not isinstance(args, dict):
            raise CmdError("invalid", f"{name}: arguments are one JSON object of named fields",
                           {"args": cmd.args})
        c = Call(store, name, None, caller)
        resources = []

        def resolve(ref, value, path):
            t = self.types.get(ref)
            if t is None:
                raise CmdError("failed", f"{name}: unknown domain type {ref}")
            value = schema.validate(t.schema, value, path)
            if not t.resolve:
                return value
            try:
                value = t.resolve(value, c, path)
                resources.append((ref, value))
                if t.also is not None:
                    resources.extend(t.also(value, c))
                return value
            except (CmdError, schema.SchemaError):
                raise
            except Exception as e:   # a bug in a resolver (a plugin's, later) fails this call, never the transport
                raise CmdError("failed", f"{name}: resolving {path or ref} failed: {type(e).__name__}: {e}")
        try:
            c.args = schema.validate(cmd.args, args, "", resolve)
        except schema.SchemaError as e:
            data = {"path": e.path, "args": cmd.args}
            if e.schema is not None:
                data["expected"] = e.schema
            if getattr(e, "errors", None):   # a function argument's parse/type errors, with line and column (fns.py)
                data["errors"] = e.errors
            raise CmdError("invalid", f"{name}: {e}", data)
        return c, resources

    def resolve(self, store, name, args, caller, info=None):
        """What a call's domain-type arguments name, without running it: [[type, canonical value, [the names a
        grant may match it by]]]. A hub asks a peer this before deciding a call it forwards (peercmds.py). `info` (a
        dict) gets "decision": (allow|ask|deny, why), what the grants here say about `caller` running it, and
        "versions" (_versions)."""
        cmd = self.get(name) if isinstance(name, str) else None
        if cmd is None:
            raise CmdError("not_found", f"no command {name!r}")
        c, resources = self._prepare(store, cmd, {} if args is None else args, caller)
        if info is not None:   # and the versions and stable ids of what it names (a hub compares them after an OK)
            info["decision"] = self.decide(store, caller, name, resources, c)
            info["versions"] = self._versions(store, resources)
        out = []
        for ref, value in resources:
            t = self.types.get(ref)
            names = []
            if t is not None and t.grant_names is not None:
                try:
                    names = [x for x in t.grant_names(value, c) if isinstance(x, str)]
                except Exception:
                    names = []
            out.append([ref, value, names])
        return out

    def describe(self, name=None):
        if name is None:
            with self.lock:
                return {"commands": [c.describe() for _, c in sorted(self.commands.items())],
                        "types": {k: {"doc": t.doc, "schema": t.schema} for k, t in sorted(self.types.items())}}
        cmd = self.get(name)
        return cmd.describe() if cmd else None

    def complete(self, store, type_name, prefix, caller):
        t = self.types.get(type_name)
        if t is None or t.complete is None:
            return []
        try:
            return [x for x in t.complete(prefix, Call(store, None, {}, caller)) if isinstance(x, str)][:200]
        except Exception:
            return []
