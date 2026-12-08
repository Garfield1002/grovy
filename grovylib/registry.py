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

Phase 1 (this file): no grants yet. What a caller may do is only "user_only commands need the user", and the only
callers that count as the user are HTTP requests with the login cookie: a socket caller can't be told apart from a
session's Bash until sessions get sockets of their own (phase 2), so it never counts as the user.
"""
import difflib
import json
import re
import threading

from . import schema

NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}(\.[a-z][a-z0-9_-]{0,31}){1,3}")
# The approved verbs (docs/commands.md, "Naming"): a core command with another verb fails a test; a plugin's loads
# with a warning. `open` is for page-only commands.
VERBS = ("list", "get", "new", "remove", "set", "rename", "start", "stop", "restart", "resume", "send", "answer",
         "cancel", "finish", "open")
# Error codes, what HTTP status each is sent with, and the CLI's exit code for it.
ERRORS = {"invalid": (400, 2), "not_found": (404, 3), "denied": (403, 4), "conflict": (409, 5),
          "unavailable": (503, 6), "failed": (500, 1),
          "gone": (410, 7)}   # (gone: a stream's bytes before what it still keeps; data.earliest says where to read)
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
    """Who is calling. `principal` is "user" or "session" (and later "plugin:NAME", "peer:NAME"); `session` the
    session the call came from, if any (what `self` means); `cwd` where a CLI call ran. Worked out by the
    transport from what the caller presented, never from what it claims."""

    def __init__(self, principal, session=None, cwd=None):
        self.principal, self.session, self.cwd = principal, session, cwd

    @classmethod
    def user(cls):
        return cls("user")

    @property
    def is_user(self):
        return self.principal == "user"


class Call:
    """What a command's function gets."""

    def __init__(self, store, name, args, caller):
        self.store, self.name, self.args, self.caller = store, name, args, caller
        self.resources = []   # (domain type, value) pairs the arguments named, once resolved


class Command:
    def __init__(self, name, fn, args=None, doc="", returns=None, read=False, destructive=False, user_only=False,
                 columns=None, positional=None, files=None, owner="grovy", depends=None, caller_independent=False,
                 volatile=None):
        self.name, self.fn, self.doc, self.owner = name, fn, doc, owner
        self.args = args if args is not None else {}
        self.returns = returns
        self.read, self.destructive, self.user_only = bool(read), bool(destructive), bool(user_only)
        self.columns = list(columns or [])
        self.files = list(files or [])   # text arguments the CLI may read from a file (--html @page.html)
        # Read commands: the invalidation keys a watch over it is recomputed on ("session:{session}", formatted with
        # the resolved arguments; or a function of them), and whether its result is the same whoever asks (then
        # one computation serves every watcher). grovylib/objects.py.
        self.depends = depends if callable(depends) else list(depends or [])
        self.caller_independent = bool(caller_independent)
        self.volatile = list(volatile or [])   # top-level result fields that aren't state (a clock): not a change
        # The CLI's positional arguments, in order (default: the required ones, in the order the schema lists them).
        props = self.args.get("properties") or {}
        req = self.args.get("required") or []
        self.positional = list(positional) if positional is not None else [k for k in props if k in req]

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
        return d


class DomainType:
    """A reference to something grovy knows (`grovy:session`): its own schema, and resolve(value, call) returning
    the canonical value or raising CmdError (not_found for a name that doesn't exist). complete(prefix, call)
    lists candidates for pickers and tab completion."""

    def __init__(self, name, schema_=None, resolve=None, complete=None, doc=""):
        self.name, self.doc = name, doc
        self.schema = schema_ or {"type": "string"}
        self.resolve, self.complete = resolve, complete


class Registry:
    def __init__(self):
        self.lock = threading.Lock()
        self.commands = {}
        self.types = {}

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
        with self.lock:
            if name in self.commands:
                raise ValueError(f"{name}: already defined")
            self.commands[name] = cmd
        return cmd

    def type(self, name, schema_=None, resolve=None, complete=None, doc=""):
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*:[a-z][a-z0-9_-]*", name):
            raise ValueError(f"domain type {name!r}: owner:name, e.g. grovy:session")
        if schema_ is not None:
            schema.check_schema(schema_, name)
        with self.lock:
            if name in self.types:
                raise ValueError(f"{name}: already defined")
            self.types[name] = DomainType(name, schema_, resolve, complete, doc)

    def get(self, name):
        with self.lock:
            return self.commands.get(name)

    # ------------------------------------------------------------ authorization (phase 2 fills this in)
    def authorize(self, store, caller, name, resources):
        """Whether `caller` may run command `name` on `resources` (a list of (domain type, canonical value) pairs,
        from the call's domain-type arguments): "allow", "ask" or "deny". The one place grants are decided, for calls
        and (phase 3) for a handle's origin on every access. Phase 1: only user_only matters, checked in call()."""
        return "allow"

    def names(self):
        with self.lock:
            return sorted(self.commands)

    def near(self, name, n=3):
        return difflib.get_close_matches(name, self.names(), n=n, cutoff=0.5)

    # ------------------------------------------------------------ calling
    def call(self, store, name, args, caller, info=None):
        """Validate and run one command. Returns its JSON result; raises CmdError. `info` (a dict), if given, gets
        the validated arguments ("args") and the resolved resources ("resources"): what a watch keys and re-checks on."""
        cmd = self.get(name) if isinstance(name, str) else None
        if cmd is None:
            near = self.near(name) if isinstance(name, str) else []
            raise CmdError("not_found", f"no command {name!r}" + (": did you mean " + ", ".join(near) + "?"
                                                                  if near else " (grovy help lists them)"),
                           {"near": near} if near else None)
        if cmd.user_only and not caller.is_user:
            raise CmdError("denied", f"{name} is yours alone: it can only be run from the phone")
        if args is None:
            args = {}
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
            raise CmdError("invalid", f"{name}: {e}", data)
        c.resources = list(resources)   # what a handle the command makes records as its origin (objects.py)
        if info is not None:
            info["args"], info["resources"] = c.args, list(resources)
        decision = self.authorize(store, caller, name, resources)
        if decision != "allow":   # phase 2 turns "ask" into a question on the phone
            raise CmdError("denied", f"{name}: not allowed for this caller" + (" without asking" if decision == "ask" else ""))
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
