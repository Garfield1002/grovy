"""Daemon plugins: grovy's built-in ones (plugins/*.py in the grovy folder, such as git.py) and the user's own
(~/.config/grovy/plugins/*.py), loaded once when grovyd starts (restart it to reload). A user's plugin with the same
file name as a built-in one replaces it.

Each plugin file defines setup(grovy) and uses only the Api object it is given (examples/plugin.py shows it all).
A plugin runs inside the daemon with the daemon's rights, like the rest of grovy: it is the user's own code.
What grovy guarantees in return: callbacks run one at a time on a worker thread of their own, never while Store's
lock is held, so a slow or failing plugin can't stall hooks, permissions or the page. Errors are logged and skipped.
GROVY_PLUGINS=0 loads none (to rule them out when something misbehaves).
"""
import copy
import importlib.util
import json
import os
import queue
import re
import secrets
import sys
import threading
import time
import traceback

from . import core, objects, registry, schema
from .registry import CmdError

NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ROUTE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}(/[A-Za-z0-9][A-Za-z0-9_.-]{0,63}){0,3}")
EVENTS = ("event", "state", "notify", "stop")   # (stop: run by stop(), never queued)
QUEUE_MAX = 1000
STOP_TIMEOUT = 3          # seconds every plugin's "stop" handlers get, together, as grovyd stops
SETUP_TIMEOUT = 10        # seconds for one plugin's setup(); past that it is skipped (and its thread left behind)
ROUTE_TIMEOUT = 30        # seconds a route (or a `grovy x` command) may take before it gets 504
ROUTES_RUNNING = 8        # routes/commands running at once (hung ones included); more get 503, so they can't use up the server
USER_RESERVED = 2         # of those, kept for the user (the phone's routes and commands): sessions can't take them all
OTHER_PER_CALLER = 3      # at most this many at once for one caller other than the user (a session, a watch, ...)
BUSY = "too many plugin requests"   # how a refusal for want of a slot starts (search.find waits and tries again)
ANSWER_MAX = 4 * 1024 * 1024
DOWNLOADS_MAX = 4000      # file offers kept at once (grovy.download); the oldest are dropped past this
BUILTIN_DIR = os.path.join(core.HERE, "plugins")
# Verbs a plugin may use beside the approved ones (registry.VERBS) without a warning: what a remote does (git, GitHub
# and Overleaf have no better word for them).
QUIET_VERBS = ("pull", "push", "fetch", "merge")
# Nouns that are grovy's own (docs/commands.md, "Naming"): a plugin of that name can't define commands.
CORE_NOUNS = frozenset({"session", "page", "permission", "prompt", "issue", "project", "machine", "extension", "plugin",
                        "theme", "model", "rule", "stream", "grovy", "command", "ask", "grant", "login", "cell",
                        "promise", "watch", "notification", "widget", "search"})
# A route's (status, value) answer from a command function: the error code each status becomes.
STATUS_ERROR = {**registry.STATUS_CODE, 410: "gone", 504: "unavailable"}
GROVY_KEY = json.dumps(["grovy", None])   # the slot key of grovy itself (a shared watch's recompute)
DEFINE_META = {"doc", "returns", "read", "destructive", "user_only", "user_only_args", "handles", "depends",
               "caller_independent", "columns", "positional", "files", "volatile", "every", "other_session",
               "search"}


def log(msg):
    print(f"grovyd: {msg}", file=sys.stderr, flush=True)


def _slot_key(caller):
    """Whose share of the plugin slots a call takes: a rule's are its creator's (one session can't multiply its share
    by making rules), and every rule you made shares one key (they aren't you: the phone's reserve stays yours)."""
    if getattr(caller, "rule", None) is not None:
        c = caller.creator
        if c is None or c.is_user:
            return json.dumps(["rules-of", "user"])
        return json.dumps(["rules-of", c.principal, c.session])
    return json.dumps([caller.principal, caller.session])


class Api:
    """What setup(grovy) receives. Everything here is safe to call from any thread."""

    def __init__(self, host, name):
        self._host, self.name = host, name
        self._open = True    # on() and route() work only during setup(): a late registration can't sneak in
        self._dead = False   # a plugin that failed to load can't use anything, even from a thread it left running

    def _alive(self, what):
        if self._dead:
            raise RuntimeError(f"grovy.{what}: plugin {self.name} failed to load")

    def _register(self, what, add):
        """Under the host's lock, so the end of setup() (and a rollback) can't interleave with a registration."""
        with self._host.reg_lock:
            self._alive(what)
            if not self._open:
                raise RuntimeError(f"grovy.{what}: only works inside setup()")
            add()

    def on(self, event, fn=None):
        """grovy.on("event", fn): fn(session, record) for each event the conversation records (UserPromptSubmit,
        Stop, PermissionRequest, PermissionResult, Notification, ...; record is a copy).
        grovy.on("state", fn): fn(session, old, new) when a session's state changes (idle, working, needs_input, ...).
        grovy.on("notify", fn): fn(session, kind, text) at the moments GROVY_NOTIFY_CMD runs (input, done, error).
        grovy.on("stop", fn): fn() once as grovyd stops on purpose (SIGTERM, Ctrl-C), on the stopping thread, with
        STOP_TIMEOUT seconds for every plugin's together; this Api is already closed then (nothing of grovy's can be
        used): only let go of what you hold outside grovy (processes you started). Never on a crash, a kill, SIGHUP
        (`tmux respawn-pane -k`) or an in-place restart: deal with those at the next start too.
        Also usable as a decorator: @grovy.on("state")."""
        if event not in EVENTS:
            raise ValueError(f"grovy.on: unknown event {event!r} (one of {', '.join(EVENTS)})")
        if fn is None:
            return lambda f: self.on(event, f)
        if not callable(fn):
            raise TypeError("grovy.on needs a function")
        self._register("on", lambda: self._host.handlers[event].append((self.name, fn)))
        return fn

    def route(self, method, path, fn=None):
        """grovy.route("GET", "stats", fn) answers /api/x/PLUGIN/stats, behind grovy's login like the rest of the API.
        fn(request) gets request.method, .path, .query (dict of str) and .body (the JSON object, for POST), and returns
        a JSON-able value (status 200) or (status, value). POST bodies must be JSON, as for grovy's own API."""
        method = str(method).upper()
        if method not in ("GET", "POST"):
            raise ValueError("grovy.route: method must be GET or POST")
        if not ROUTE_RE.fullmatch(str(path)):
            raise ValueError(f"grovy.route: bad path {path!r} (letters, digits, _ . -, up to 4 parts)")
        if fn is None:
            return lambda f: self.route(method, path, f)
        if not callable(fn):
            raise TypeError("grovy.route needs a function")
        self._register("route", lambda: self._host.routes.__setitem__((self.name, method, path), fn))
        return fn

    def command(self, fn):
        """grovy.command(fn) (or @grovy.command): fn(cmd) answers `grovy x PLUGIN ...` run from inside a session, so a
        plugin can give the session's Claude a verb (the file-sharing plugin uses it: `grovy x share FILE`). cmd has
        .args (the words after the plugin name), .session (the session it ran in, or None) and .cwd (where it ran, for
        resolving a relative path). Return the text to print, or (status, text) with a non-zero status for an error on
        stderr. One handler per plugin; runs on a thread of its own with the route deadline. Only works inside setup()."""
        if not callable(fn):
            raise TypeError("grovy.command needs a function")
        self._register("command", lambda: self._host.commands.__setitem__(self.name, fn))
        return fn

    def download(self, path, name=None, session=None):
        """grovy.download(path) offers a file on disk to the phone and returns a URL ("/xfile/..") to put in a widget or
        a page. The file is NOT copied: grovy serves it straight from PATH (an absolute path), behind its login, always
        as a download (never rendered). name is the download's file name (default: PATH's). Usable from any thread."""
        self._alive("download")
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ValueError("grovy.download: path must be an absolute path")
        fname = core.safe_filename(name or path)
        token = secrets.token_hex(16)
        with self._host.dl_lock:
            self._host.downloads[token] = {"path": path, "name": fname, "plugin": self.name,
                                           "session": session if isinstance(session, str) else None}
            while len(self._host.downloads) > DOWNLOADS_MAX:   # bounded: drop the oldest offer
                self._host.downloads.pop(next(iter(self._host.downloads)))
        return f"/xfile/{token}"

    def protected(self, path):
        """grovy.protected(path): None, or why `path` (absolute; made canonical here) is in grovy's own folders (its
        settings, state, sockets: grants.json, peers.json, the login token...). A plugin that reads or writes a file
        itself, not through a grovy:path argument the grants see, refuses such a path to every caller but the user
        (call.caller.is_user). Usable from any thread."""
        self._alive("protected")
        from . import protect
        return protect.protected(path)

    # ---- commands (docs/commands.md): named, typed actions every surface calls the same way
    Error = CmdError   # raise grovy.Error(code, message, data=None) in a command: invalid, not_found, conflict, ...

    def _caller(self):
        return registry.Caller(f"plugin:{self.name}")

    def _full(self, name, what):
        if self.name in CORE_NOUNS or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", self.name):
            raise ValueError(f"grovy.{what}: a plugin named {self.name!r} can't name commands (its name must start "
                             f"with a letter and not be one of grovy's own nouns)")
        if not isinstance(name, str) or not name:
            raise ValueError(f"grovy.{what}: a name such as 'pr.merge'")
        return name if name.startswith(self.name + ".") else f"{self.name}.{name}"

    def define(self, name, fn=None, args=None, **meta):
        """grovy.define("pr.merge", fn, args={...}, doc="...", ...) (or @grovy.define("pr.merge", args=...)): a command
        named PLUGIN.NAME (the plugin's name is put in front if it isn't there), callable from the CLI
        (`grovy github pr merge`), the page (grovy.call), scripts and other plugins, as every command is. fn(call) gets
        call.args (checked against `args`, defaults filled), call.caller (who: call.caller.is_user for the phone),
        call.session (the calling session, None if none), call.cwd and call.deadline (time.monotonic() by which to
        answer); call.query and call.body are call.args too, so a route's function can serve as a command's. It returns
        a JSON value, or raises grovy.Error(code, message, data); a route's (status, value) answer works too (a status
        of 400 or more becomes the matching error, value["error"] its message). It runs on a thread of its own with the
        route deadline, never under grovy's lock; any other exception is `failed` for that call.
        args: an object schema ({"type": "object", "properties": ..., "required": [...]}), or just its properties (then
        every one without a "default" is required). meta: doc, returns (a schema the result is checked against),
        read, depends (a list of invalidation keys, "git:{session}"), caller_independent, volatile, destructive,
        user_only (only the user may run it: what is the user's own decision), user_only_args (arguments only the user
        may give: anyone else giving one, even its default, is denied), handles, columns, positional, files,
        other_session ("ask" or "ask_sessions": the built-in defaults ask you before it acts on what belongs to another
        session, as for typing into one, or stopping one; see grovy.type's in_session).
        A verb outside grovy's list (registry.VERBS) loads with a warning (grovy plugin list). Only inside setup()."""
        bad = set(meta) - DEFINE_META
        if bad:
            raise TypeError(f"grovy.define: unknown option {', '.join(sorted(bad))}")
        if fn is None:
            return lambda f: self.define(name, f, args, **meta)
        if not callable(fn):
            raise TypeError("grovy.define needs a function")
        full = self._full(name, "define")
        if args is not None and not (isinstance(args, dict) and args.get("type") == "object"):
            if not isinstance(args, dict):
                raise ValueError(f"grovy.define {full}: args is a schema, or a dict of its properties")
            args = {"type": "object", "properties": args,
                    "required": [k for k, v in args.items() if not (isinstance(v, dict) and "default" in v)]}
        dep = meta.get("depends")
        if dep is not None and not (isinstance(dep, (list, tuple)) and all(isinstance(k, str) for k in dep)):
            raise ValueError(f"grovy.define {full}: depends is a list of invalidation keys")
        host, plugin, returns = self._host, self.name, meta.get("returns")

        def run(call):
            return host.run_command(plugin, full, fn, call, returns)

        def add():
            host.store.registry.define(full, run, args, owner=f"plugin:{plugin}", **meta)
            verb = full.rsplit(".", 1)[1]
            if verb not in registry.VERBS and verb not in QUIET_VERBS:
                host.warn(plugin, f"{full}: {verb!r} isn't one of grovy's verbs ({', '.join(registry.VERBS)})")
        self._register("define", add)
        return fn

    def type(self, name, schema=None, resolve=None, complete=None, doc="", in_session=False, listed_by=None):
        """grovy.type("pr", schema={...}, resolve=fn, complete=fn, doc=...): a domain type PLUGIN:NAME, for arguments
        written {"$ref": "github:pr"}. resolve(value, call) returns the canonical value or raises grovy.Error
        (not_found for one that doesn't exist); grants name the resource by that value. complete(prefix, call) lists
        candidates for pickers and tab completion. Both run like a command's function (a thread, the deadline).
        in_session=True: canonical values are SESSION/...; a call naming one names that grovy:session too, so grants
        on the session, a command's other_session ask and an ask's consent see it. listed_by: the command of yours
        that lists these ("process.list"): a caller other than the user gets candidates only where its grants allow
        that command (else none: completion lists names). Only inside setup()."""
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
            raise ValueError("grovy.type: a name such as 'pr' (lowercase)")
        full = f"{self.name}:{name}"
        self._full(name, "type")   # the same rule on the plugin's own name
        for f, what in ((resolve, "resolve"), (complete, "complete")):
            if f is not None and not callable(f):
                raise TypeError(f"grovy.type: {what} must be a function")
        host, plugin = self._host, self.name

        def resolve_(value, call, path):
            return host.run_type(plugin, full, resolve, value, call)

        def complete_(prefix, call):
            return host.run_complete(plugin, complete, prefix, call)
        def add():
            reg = host.store.registry
            reg.type(full, schema, resolve_ if resolve else None, complete_ if complete else None, doc,
                     owner=f"plugin:{plugin}")
            if in_session:
                reg.types[full].also = _session_of
            if listed_by:
                reg.types[full].listed_by = f"{plugin}.{listed_by}"
        self._register("type", add)
        return full

    def call(self, name, args=None, caller=None):
        """Run a command (grovy's own or any plugin's): its result, or raises grovy.Error. As this plugin
        (principal plugin:NAME: grants decide, and a user_only command is refused), or on behalf of `caller`, a
        call.caller this plugin was given: what that caller may do, never more. Never call it under a lock of yours
        that the command could need. Usable from any thread, after setup() too."""
        self._alive("call")
        if caller is None:
            caller = self._caller()
        elif not isinstance(caller, registry.Caller):
            raise TypeError("grovy.call: caller is the .caller of a call this plugin was given")
        elif caller.principal == "grovy":
            # grovy itself (a shared watch's recompute: a caller-independent read), whom grants don't restrict.
            # Passed on, it would act past every grant; and a read shared by everyone acts for no one: refused.
            raise registry.CmdError("denied", f"{name}: a caller-independent read can't act on behalf of its caller "
                                              "(it is shared by everyone who watches it)")
        store = self._host.store
        return copy.deepcopy(store.registry.call(store, name, args, caller))

    def _origin(self, caller, what, default):
        """(caller, command, resources) an object a plugin makes records as its origin (re-checked on every access):
        this plugin's own; or, given `caller`, whose it is: a call.caller this plugin was given (its own authority,
        re-checked, so revoking that caller's grant revokes the object), or the call itself (`call`: its command and
        the resources its arguments named, so revoking the caller's grant for that command on those revokes it)."""
        if caller is None:
            return self._caller(), default, []
        call = caller if isinstance(caller, PluginCall) else None
        c = call.caller if call is not None else caller
        if not isinstance(c, registry.Caller):
            raise TypeError(f"grovy.{what}: caller is a call this plugin was given, or its .caller")
        if c.principal == "grovy":   # a caller-independent read's recompute acts for no one (see call())
            raise registry.CmdError("denied", f"grovy.{what}: a caller-independent read can't make an object on "
                                              "behalf of its caller (it is shared by everyone who watches it)")
        if call is not None:
            return c, call.name, [tuple(r) for r in call.resources]
        return c, default, []

    def cell(self, value=None, ttl=None, caller=None):
        """A cell: a value that changes, which others watch (`grovy watch HANDLE`, /api/watch?handle=). Returns an object
        with .handle ({"$watch": id}: put it in a result to hand it out), .id, .set(value) (watchers hear only when the
        value really changed; returns its version) and .remove(). Kept in memory: gone when grovyd restarts. ttl:
        seconds it lives after its last change (default a day). caller: whose it is (a call you were given, or its
        .caller; default: this plugin's): its origin, re-checked on every access."""
        self._alive("cell")
        objs = self._host.store.objects
        c, command, resources = self._origin(caller, "cell", "cell.new")
        hid, w = objs.cell_new(c, command, value, resources, ttl=ttl)
        return PluginCell(objs, hid, w)

    def stream(self, name=None, type=None, ttl=None, path=None, caller=None):
        """A stream of bytes (docs/commands.md, "Stream"). Without path: an open stream, written with .write(bytes or
        text) and ended with .close() (or .close(error="why")). With path (absolute): that file as it is now, served
        from disk, never copied; its original bytes or nothing (a later change makes reads fail). Returns an object with
        .handle ({"$stream": id}), .id, .url ("/api/stream/ID": a download for the phone), .write, .close, .remove.
        An open stream fails when grovyd restarts. name: its file name; type: its media type. caller: as for cell()
        (a stream made for a caller other than you also counts against that caller's share of streams)."""
        self._alive("stream")
        res = []
        if path is not None:
            if not isinstance(path, str) or not os.path.isabs(path):
                raise ValueError("grovy.stream: path must be an absolute path")
            path = os.path.realpath(path)
            res = [("grovy:path", path)]
        objs = self._host.store.objects
        c, command, given = self._origin(caller, "stream", "stream.new")
        sid, w = objs.stream_new(c, command, given + [r for r in res if r not in given], name=name, ctype=type,
                                 open_=path is None, path=path, ttl=ttl, inside=True)
        return PluginStream(objs, sid, w)

    def promise(self, caller=None, ttl=None):
        """A promise: one value, later (docs/commands.md, "Promise / Resolver"). Returns an object with .handle
        ({"$promise": id}: put it in a result to hand it out), .id, .resolve(value) and .reject(code, message), once
        (a second time: grovy.Error conflict). Its holders read it with `grovy promise get ID [--wait S]` or watch it
        (`grovy watch --handle ID`: {state: pending | resolved | rejected, value | error}). The Resolver stays with
        you. A promise still pending when grovyd restarts is rejected (failed: interrupted), never resolved later.
        caller: whose it is, as for cell() (default: this plugin's). ttl: seconds it lives after it settles (or is
        made), default a day."""
        self._alive("promise")
        objs = self._host.store.objects
        hid, r = objs.promise_new(*self._origin(caller, "promise", "promise.new"), ttl=ttl)
        return PluginPromise(objs, hid, r)

    def authorized(self, call):
        """Whether the authority `call` (a call this plugin was given) had still holds: its caller may still run its
        command on the resources its arguments named (one grants decision, as a handle's origin is re-checked; only
        "allow" counts). For work that outlives the call: re-check it as you go and stop when it no longer holds.
        The user always may; never raises."""
        self._alive("authorized")
        if not isinstance(call, PluginCall):
            raise TypeError("grovy.authorized: a call this plugin was given")
        store = self._host.store
        try:
            return store.registry.authorize(store, call.caller, call.name, [tuple(r) for r in call.resources]) == "allow"
        except Exception:
            return False

    def principal(self, caller):
        """A stable id for who a call.caller is, to remember who owns something of yours across restarts and renames:
        "user", "local", "session:<its stable id>" (the same session whatever it is renamed to; a new session of the
        same name is another), "peer:HUB/PRINCIPAL" (another machine's caller as its hub attests it: NOT stable for a
        hub's session, which the peer protocol names by its name: a later hub session given the same name is the same
        principal here), "plugin:NAME"; a rule's is its creator's (it acts on their authority). None when it can't be told (a session without a stable id, sessions.json
        unreadable): treat that caller as owning nothing, never as someone else."""
        if isinstance(caller, PluginCall):
            caller = caller.caller
        if not isinstance(caller, registry.Caller):
            raise TypeError("grovy.principal: a call.caller this plugin was given")
        if getattr(caller, "rule", None) is not None:
            c = caller.creator
            return None if c is None or c.rule is not None else self.principal(c)
        if caller.is_user:
            return "user"
        if caller.principal == "session":
            from . import sessions
            try:
                reg = sessions.registry()
                e = reg.get(sessions.canonical_name(reg, caller.session)) if caller.session else None
            except (OSError, ValueError):
                return None
            sid = e.get("created") if isinstance(e, dict) else None
            return None if sid is None else f"session:{sid}"
        if caller.principal == "grovy":
            return None
        return str(caller.principal)

    def contained(self, caller):
        """Why `caller` (a call.caller, or a call) may run inside a container or sandbox of its own, or None when it
        surely doesn't: for what would escape one (starting a process on this machine, on grovyd's side of it).
        None for you, `local` (a program here, outside every session), a plugin, and a session of this machine
        whose sessions.json entry names no launcher while sessions start without a GROVY_CLAUDE wrapper. A reason
        for a session that runs in a launcher (its entry's "launcher"), one grovy can't look up, one started through
        GROVY_CLAUDE (a wrapper grovy can't see into), another machine's session (its hub doesn't say), and anyone
        else it can't tell: never a guess. A rule is its creator. Cheap (it reads sessions.json); never raises."""
        self._alive("contained")
        if isinstance(caller, PluginCall):
            caller = caller.caller
        seen = 0
        while isinstance(caller, registry.Caller) and getattr(caller, "rule", None) is not None and seen < 8:
            caller, seen = caller.creator, seen + 1
        if not isinstance(caller, registry.Caller) or getattr(caller, "rule", None) is not None:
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
            e = reg.get(sessions.canonical_name(reg, caller.session))
        except (OSError, ValueError) as ex:
            return f"sessions.json can't be read ({ex}): whether session {caller.session} runs in a container can't be told"
        if not isinstance(e, dict):
            return f"session {caller.session} isn't in sessions.json: whether it runs in a container can't be told"
        lch = e.get("launcher")
        if lch:
            name = lch.get("name") if isinstance(lch, dict) else None
            return (f"session {caller.session} runs in a container (launcher {name or '?'}): what it starts here "
                    "would run outside it")
        if core.env("CLAUDE") is not None:
            return (f"sessions start through GROVY_CLAUDE ({core.env('CLAUDE')[:80]}), a wrapper grovy can't see into: "
                    f"whether session {caller.session} runs in a container can't be told")
        return None

    def environ(self, caller):
        """The environment for a program started on behalf of `caller` (a call.caller, or a call): grovyd's own,
        without what names the pane or session grovyd itself runs in (GROVY_SESSION, GROVY_SOCK, TMUX_PANE), and for a
        session of this machine (a rule: its creator) that session's GROVY_SESSION and GROVY_SOCK, so what the program
        asks grovy is asked as that session, under its grants, never as `local`. A new dict."""
        self._alive("environ")
        if isinstance(caller, PluginCall):
            caller = caller.caller
        seen = 0
        while isinstance(caller, registry.Caller) and getattr(caller, "rule", None) is not None and seen < 8:
            caller, seen = caller.creator, seen + 1
        env = {k: v for k, v in os.environ.items()
               if k not in ("GROVY_SESSION", "CCS_SESSION", "GROVY_SOCK", "CCS_SOCK", "TMUX_PANE")}
        if isinstance(caller, registry.Caller) and caller.principal == "session" and caller.session:
            env["GROVY_SESSION"] = caller.session
            sock = core.session_sock_path(caller.session)
            if sock:
                env["GROVY_SOCK"] = sock
        return env

    def jobs(self, noun, run, **options):
        """The shared job helper (grovylib/jobs.py; not a primitive: a record, a cell, a stream and a promise of
        yours): work that outlives the call that started it, owned by its caller, persisted in data_dir(), marked
        `interrupted` (never resumed) when grovyd restarts. plugins/transfer.py uses it; see grovylib/jobs.py.
        A plugin may run several kinds (nouns): one keeps its records in data_dir(), each other one in a folder of its
        own there (jobs-NOUN). Which one is decided once and remembered (data_dir()/jobs.kind: the first kind ever
        made, as before that file existed), so a kind's records stay in the same place whatever order the plugin
        makes its kinds in later."""
        self._alive("jobs")
        from . import jobs
        kinds = self.__dict__.setdefault("_job_kinds", [])
        if not isinstance(noun, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", noun):
            raise ValueError("grovy.jobs: a noun such as 'transfer' (lowercase)")
        if noun in kinds:
            raise ValueError(f"grovy.jobs: {noun!r} is made already (one helper per kind of job)")
        first = self._jobs_first(noun, not kinds)
        folder = None if first == noun else os.path.join(self.data_dir(), f"jobs-{noun}")
        kinds.append(noun)
        return jobs.Jobs(self, noun, run, folder=folder, **options)

    def _jobs_first(self, noun, first_now):
        """The kind of job whose records live in data_dir() itself: the one data_dir()/jobs.kind names, else (written
        now) the first made in this run, which is the one that had data_dir() before that file existed."""
        mark = os.path.join(self.data_dir(), "jobs.kind")
        try:
            with open(mark) as f:
                got = json.loads(f.read())
            if isinstance(got, str) and got:
                return got
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            return noun if first_now else None
        if not first_now:
            return None
        try:
            core.atomic_write_json(mark, noun)
        except Exception:
            pass
        return noun

    def authorize(self, call, resources):
        """What the grants say about the caller of `call` (a call this plugin was given) running that same command on
        more resources than its arguments named: [(domain type, canonical value)], e.g. [("grovy:tree", "/a/b")] for a
        folder and everything below it. Returns (decision, why): "allow", "ask" or "deny". It never asks anyone:
        treat anything but "allow" as a refusal (or an ask the caller should make on its own)."""
        self._alive("authorize")
        store = self._host.store
        return store.registry.decide(store, call.caller, call.name, [(str(t), v) for t, v in resources], call)

    def protected(self, path, tree=False):
        """Why a caller other than the user may not act on canonical `path` (tree=True: a folder and everything below
        it, so one holding them counts too): it is in grovy's own folders (its settings: grants, plugins, peers; its
        state: the login token, sessions, keys), or None when it isn't. The dispatcher already refuses a grovy:path
        or grovy:entry argument there for anyone but the user, and grovy:tree resources you authorize(); use this for
        paths you reach on your own (a walk, a served folder). Cheap; never raises."""
        self._alive("protected")
        from . import protect
        try:
            return protect.why(path, tree=bool(tree))
        except Exception:
            return "grovy's own folders can't be told apart now"

    def own_folders(self):
        """{(device, inode)} of grovy's own folders (see protected()): compare a folder met in a walk with them, so a
        bind mount of one elsewhere is never read or written for anyone but the user."""
        self._alive("own_folders")
        from . import protect
        return set(protect.ids())

    def invalidate(self, *keys):
        """What the keys name may have changed: watches over read commands that depend on them (depends=[...]) are
        recomputed, and watchers hear only if the result really changed. Cheap; usable from any thread."""
        self._alive("invalidate")
        if keys:
            self._host.store.objects.invalidate(*[str(k) for k in keys])

    def watched(self, key):
        """Whether someone follows a watch that depends on invalidation key `key` now (a watch over one of your read
        commands with depends=[...]): a poller or sampler can work only for what is watched. Cheap."""
        self._alive("watched")
        return self._host.store.objects.watched(str(key))

    # ---- twig at the boundary (grovylib/fns.py): what grovy's own list commands do with where/sort_by
    @staticmethod
    def fn(input=None, doc=""):   # noqa: A002
        """The schema of a twig function argument, Fn<input, _>: grovy.fn(input=ITEM_SCHEMA, doc="..."). The caller
        gives source text or a core; the dispatcher compiles and type-checks it against `input` (a misspelt field is
        invalid before your command runs), and your command gets the core in call.args."""
        from . import fns
        return fns.fn_schema(input, doc=doc)

    def where(self, call, items, label=None):
        """`items` through the call's own `where` (keep those it gives true for) and `sort_by` (order by its value)
        arguments, as grovy's list commands do (session.list --where): evaluated here, outside every lock, on the
        caller's twig budget. A condition that isn't true or false for some item is `invalid` for the whole call
        (never a guess); a spent budget `unavailable`. label(item): a name for an item in that error."""
        self._alive("where")
        from . import fns
        a = call.args if isinstance(call.args, dict) else {}
        if a.get("where") is None and a.get("sort_by") is None:
            return items
        try:
            return fns.apply_list(items, a.get("where"), a.get("sort_by"), label,
                                  who=fns.budget_key(call.caller))
        except fns.BudgetError as e:
            raise CmdError("unavailable", f"{call.name}: {e}")
        except ValueError as e:
            raise CmdError("invalid", f"{call.name}: {e}")

    def mine(self, caller, session):
        """Whether `session` (this machine's) is `caller`'s to see into as its own: True for the user, the session
        itself, and a session it started (sessions.json `starter`, while that is still the same session; the
        defaults' asks exempt the same ones); a rule's caller as its creator. False for anyone else: `local`, another
        machine's caller, grovy itself, a plugin."""
        self._alive("mine")
        c = caller
        while c is not None and getattr(c, "rule", None) is not None:
            c = c.creator
        if not isinstance(c, registry.Caller):
            return False
        if c.is_user:
            return True
        me = c.session if c.principal == "session" else None
        if not me or not isinstance(session, str):
            return False
        return session == me or registry._started_by([("grovy:session", session)])[0] == me

    def panes(self, fresh=False):
        """{pid of each pane's process: session name} for this grovyd's sessions (every pane, every window): where
        each session's process tree starts. Cached a couple of seconds; fresh=True asks tmux now. Raises RuntimeError
        when tmux can't answer (never read that as "no sessions")."""
        self._alive("panes")
        return dict(self._host.store.panes.get(bool(fresh)))

    # Copies are made under Store's lock: the originals change under other threads, and a plugin must never hold
    # (or change) grovy's own objects.
    def sessions(self):
        """The session list, as the home screen gets it (a copy)."""
        self._alive("sessions")
        self._host.store._warm_repos()   # disk reads, so before the lock
        with self._host.store.lock:
            return copy.deepcopy(self._host.store.list_sessions(warm=False))

    def session(self, name):
        """One session's detail (state, recent events, permissions, prompts), or None."""
        self._alive("session")
        self._host.store._warm_repos()
        with self._host.store.lock:
            return copy.deepcopy(self._host.store.detail(name, warm=False))

    def send(self, session, text):
        """Send a message to a session, with exactly the rules of the phone's Send button (queued while Claude is busy,
        never forced). Returns (status, result); the result is a copy."""
        self._alive("send")
        with self._host.store.lock:
            code, res = self._host.store.enqueue(session, text, False)
            return code, copy.deepcopy(res)

    def trusted_projects(self):
        """Folders a session may start in (the ones Claude won't stop at the workspace-trust dialog), as ＋ New
        session needs them: main checkouts and linked worktrees of trusted repos alike. A list of paths."""
        self._alive("trusted_projects")
        return list(self._host.store.lifecycle.trusted_projects())

    def config_dir(self):
        """The folder of the user's own grovy files (~/.config/grovy, or what GROVY_CONFIG_DIR points to)."""
        self._alive("config_dir")
        return core.config_dir()

    def projects(self):
        """The projects the phone can start an issue in (trusted folders that are git repositories): a list of
        {path, base, recent} (base: the branch an issue starts from; recent: last used, a timestamp). Runs git: call it
        from a route or a callback, not in a loop."""
        self._alive("projects")
        code, out = self._host.store.issue_projects()
        return copy.deepcopy(out) if code == 200 else []

    def start_issue(self, folder, text, start=None, name=None, note=None, ask=False, claude_args=None):
        """Start an issue owned by this plugin, like ＋ → New issue: a session in a new git worktree of `folder` (one
        of projects()), whose first message is `text`. start: a full commit hash to branch from (it must already be in
        that repository; default: the tip of its default branch). name: the session/branch name to start from
        (lowercase, digits, -). note: what Claude is told at SessionStart instead of grovy's issue note. The phone
        doesn't offer Finish issue for it: the plugin ends it with close_issue(). ask=True: Claude asks before acting
        (permission mode "default", whatever the user's own default is). claude_args: more arguments for claude (kept
        for a resume). Returns (status, {name} or error)."""
        self._alive("start_issue")
        code, res = self._host.store.create_issue(folder, text, ask is True, start=start, stem=name, note=note,
                                                  tag=self.name, extra=list(claude_args) if claude_args else None)
        return code, copy.deepcopy(res)

    def close_issue(self, name, idle_only=True):
        """End an issue this plugin started: stop its session and delete its worktree and branch (unmerged work
        included). idle_only (the default): refused, 409, while Claude is working or waits on the user. (status, msg)"""
        self._alive("close_issue")
        return self._host.store.discard_issue(name, tag=self.name, idle_only=idle_only is not False)

    def issues(self):
        """{session name: {root, base, branch, worktree, start}} of the issues this plugin started (a copy)."""
        self._alive("issues")
        with self._host.store.lock:
            return {k: {f: v.get(f) for f in ("root", "base", "branch", "worktree", "start")}
                    for k, v in self._host.store.issues.items() if v.get("tag") == self.name}

    def log(self, msg):
        log(f"plugin {self.name}: {msg}")

    def data_dir(self):
        """A folder of this plugin's own, private to you (mode 0700), kept across restarts: $STATE/plugins/NAME/."""
        self._alive("data_dir")
        d = os.path.join(core.state_dir(), "plugins", self.name)
        os.makedirs(d, mode=0o700, exist_ok=True)
        return d


def _modname(f):
    return f"grovy_plugin_{f[:-3].replace('-', '_')}"


def _scripts(folder):
    """{file name: path} of the plugins in a folder (files starting with _ are left out)."""
    try:
        return {f: os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(".py") and not f.startswith("_")}
    except OSError:
        return {}


def _session_of(value, call):
    """A grovy.type(..., in_session=True) value's session (SESSION/...), as one more resource the call names."""
    head = value.split("/", 1)[0] if isinstance(value, str) and "/" in value else None
    return [("grovy:session", head)] if head and core.valid_name(head) else []


class Request:
    def __init__(self, method, path, query, body):
        self.method, self.path, self.query, self.body = method, path, query, body


class PluginCall:
    """What a plugin's command function (and a domain type's resolve/complete) gets. query and body are args too, and
    method is "CALL", so a route's function serves as a command's unchanged."""

    def __init__(self, call, deadline):
        self.name, self.args, self.caller = call.name, call.args, call.caller
        self.session = call.caller.session   # the calling session, as identified (never what it claims)
        self.resources = [tuple(r) for r in getattr(call, "resources", None) or []]   # what its arguments named
        self.cwd = call.caller.cwd
        # a caller with less time (a search provider's budget, Caller.deadline) brings its deadline forward
        mine = getattr(call.caller, "deadline", None)
        self.deadline = min(deadline, mine) if isinstance(mine, (int, float)) else deadline
        self.method, self.path, self.query, self.body = "CALL", call.name, call.args, call.args


class PluginCell:
    def __init__(self, objs, hid, writer):
        self._objs, self.id, self._w = objs, hid, writer
        self.handle = {"$watch": hid}

    def set(self, value):
        return self._objs.cell_set(self._w, value)

    def remove(self):
        self._objs.revoke(self.id)


class PluginPromise:
    def __init__(self, objs, pid, resolver):
        self._objs, self.id, self._r = objs, pid, resolver
        self.handle = {"$promise": pid}

    # Settled on the Resolver's authority alone: a grant of the caller revoked meanwhile must not leave it pending
    # for ever (whoever reads it is checked against its origin then).
    def resolve(self, value=None):
        return self._objs.promise_settle(self._r, value=value, check=False)

    def reject(self, code="failed", message=""):
        return self._objs.promise_settle(self._r, error={"code": code, "message": message}, check=False)

    def remove(self):
        self._objs.revoke(self.id)


class PluginStream:
    def __init__(self, objs, sid, writer):
        self._objs, self.id, self._w = objs, sid, writer
        self.handle, self.url = {"$stream": sid}, f"/api/stream/{sid}"

    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8", "surrogateescape")
        return self._objs.stream_send(self._w, data)

    def close(self, error=None):   # (on the Writer's authority alone, as a promise is settled)
        return self._objs.stream_finish(self._w, error, check=False)

    def remove(self):
        self._objs.stream_remove(self._w)


def _answer(plugin, name, res, returns):
    """A plugin command's answer as a command result (raising CmdError for an error answer or a malformed one)."""
    if (isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], int) and not isinstance(res[0], bool)
            and 100 <= res[0] <= 599):   # a route's (status, value)
        code, res = res
        if code >= 300:
            msg, data = res, None
            if isinstance(res, dict) and isinstance(res.get("error"), str):
                msg, data = res["error"], {k: v for k, v in res.items() if k != "error"} or None
                try:
                    json.dumps(data, allow_nan=False)
                except (TypeError, ValueError):
                    data = None
            raise CmdError(STATUS_ERROR.get(code, "failed"), msg if isinstance(msg, str) else json.dumps(msg), data)
    if returns is not None:
        try:
            schema.validate(returns, res, "result")
        except schema.SchemaError as e:
            raise CmdError("failed", f"plugin {plugin}: {name} returned something its schema doesn't allow: {e}")
    try:
        n = len(json.dumps(res, ensure_ascii=False, allow_nan=False).encode())
    except UnicodeEncodeError:   # (a str holding surrogates: a file name that isn't UTF-8, given as Python read it)
        raise CmdError("failed", f"plugin {plugin}: {name} returned text that isn't UTF-8 (a file name read as "
                                 "bytes?): it should escape it")
    except (TypeError, ValueError):
        raise CmdError("failed", f"plugin {plugin}: {name} returned something that isn't JSON")
    if n > ANSWER_MAX:
        raise CmdError("failed", f"plugin {plugin}: {name} returned more than {ANSWER_MAX // 1048576} MB")
    return res


class Cmd:
    def __init__(self, args, session, cwd, check=None):
        self.args = [str(a) for a in args] if isinstance(args, list) else []
        self.session = session if isinstance(session, str) else None
        self.cwd = cwd if isinstance(cwd, str) else None
        self._check = check

    def check(self, name, args=None):
        """Raises grovy.Error (denied, invalid, ...) unless whoever ran `grovy x PLUGIN` may run this plugin's command
        NAME: with `args`, exactly as the command checks them (resources, conditions); without, by its name only. A
        verb that does what one of the plugin's commands does calls this first, so `grovy x` is never a way around
        the grants (an ask refuses: `grovy x` can't wait for the phone; the command form can)."""
        if self._check is not None:
            self._check(name, args)


class Plugins:
    def __init__(self, store, folder=None, builtin=None):
        self.store = store
        self.folder = folder or os.path.join(core.config_dir(), "plugins")
        self.builtin = builtin   # grovyd passes BUILTIN_DIR; None loads only the user's (as the tests do)
        self.handlers = {e: [] for e in EVENTS}
        self.routes = {}
        self.commands = {}          # plugin name -> its `grovy x` handler
        self.downloads = {}         # token -> {path, name, session}: files offered with grovy.download (served by grovyd)
        self.loaded, self.failed = [], {}
        self.warnings = {}          # plugin name -> [what it does that it shouldn't, though it loaded]
        self.apis = {}              # plugin name -> its Api (made dead when it unloads)
        self.q = queue.Queue(maxsize=QUEUE_MAX)
        self.dropped = 0
        self.thread = None
        self.running = threading.BoundedSemaphore(ROUTES_RUNNING)
        self.slot_lock = threading.Lock()
        self.others, self.per_caller = 0, {}   # slots held by callers other than the user, in all and per caller
        self.reg_lock = threading.Lock()
        self.dl_lock = threading.Lock()

    def load(self):
        if core.env("PLUGINS", "1") == "0":
            return self
        mine = _scripts(self.folder)
        # built-in ones first (unless replaced by one of the user's), then the user's, each in file-name order
        builtin = _scripts(self.builtin) if self.builtin else {}
        taken = {_modname(f) for f in mine}   # a user's a-b.py also replaces a built-in a_b.py (same module name)
        files = sorted((f, p) for f, p in builtin.items() if _modname(f) not in taken) + sorted(mine.items())
        modules = {}
        for f, path in files:
            name = f[:-3]
            modname = _modname(f)
            why = ("file name must be lowercase letters, digits, _ or - (max 32)" if not NAME_RE.fullmatch(name)
                   else f"same module name as {modules[modname]}.py" if modname in modules else None)
            if why:
                self.failed[name] = why
                log(f"plugin {f} skipped: {why}")
                continue
            modules[modname] = name
            err = self._setup(name, modname, path)
            if err:
                self.failed[name] = err
                log(f"plugin {name} failed to load: {err}")
                continue
            self.loaded.append(name)
        if self.loaded:
            log(f"plugins loaded: {', '.join(self.loaded)}")
        self._changed()
        if any(h for e, h in self.handlers.items() if e != "stop"):
            self.thread = threading.Thread(target=self._run, name="grovy-plugins", daemon=True)
            self.thread.start()
        return self

    def _setup(self, name, modname, path):
        """Import one plugin and run its setup() on a thread of its own, with a deadline. Returns an error or None.
        A plugin that fails is removed whole: what it registered, and its module."""
        api = Api(self, name)
        self.apis[name] = api
        out = {}

        def run():
            try:
                spec = importlib.util.spec_from_file_location(modname, path)
                mod = importlib.util.module_from_spec(spec)
                sys.modules[modname] = mod    # as for any import (dataclasses, pickle and others look it up there)
                spec.loader.exec_module(mod)
                if not callable(getattr(mod, "setup", None)):
                    raise TypeError("it has no setup(grovy) function")
                mod.setup(api)
            except BaseException as e:   # SystemExit included: a plugin must never stop the daemon
                out["err"] = f"{type(e).__name__}: {e}"
                traceback.print_exc(file=sys.stderr)

        t = threading.Thread(target=run, name=f"grovy-plugin-{name}", daemon=True)
        t.start()
        t.join(SETUP_TIMEOUT)
        with self.reg_lock:
            api._open = False
            err = out.get("err") or (f"setup() took longer than {SETUP_TIMEOUT}s" if t.is_alive() else None)
            if err:
                self._drop(name)
                sys.modules.pop(modname, None)
        return err

    def _drop(self, name):
        """Under reg_lock: remove everything plugin `name` registered (handlers, routes, its `grovy x` command, its
        commands and domain types, its file offers), and make its Api dead."""
        api = self.apis.pop(name, None)
        if api is not None:
            api._dead = True
        self.handlers = {e: [(n, f) for n, f in h if n != name] for e, h in self.handlers.items()}
        self.routes = {k: v for k, v in self.routes.items() if k[0] != name}
        self.commands.pop(name, None)
        self.warnings.pop(name, None)
        reg = getattr(self.store, "registry", None)
        if reg is not None:
            reg.remove_owner(f"plugin:{name}")   # its own namespace: never grovy's commands, whatever its name
        with self.dl_lock:   # download() bypasses reg_lock: its offers are dropped here
            self.downloads = {t: e for t, e in self.downloads.items() if e.get("plugin") != name}

    def unload(self, name):
        """Take a loaded plugin out: nothing it registered stays reachable (its module stays imported; a thread it
        left running finds its Api dead). Returns whether it was loaded."""
        with self.reg_lock:
            if name not in self.loaded:
                return False
            self.loaded.remove(name)
            self._drop(name)
        log(f"plugin {name} unloaded")
        self._changed()
        return True

    def stop(self, timeout=STOP_TIMEOUT):
        """grovyd is stopping on purpose: close every plugin's Api (a job of theirs that ends now is left as it was,
        and the next start says interrupted), then run their "stop" handlers, all at once, for at most `timeout`
        seconds in all. Never raises."""
        with self.reg_lock:
            for api in self.apis.values():
                api._dead = True
            todo = list(self.handlers.get("stop") or [])
        threads = []
        for name, fn in todo:
            def run(name=name, fn=fn):
                try:
                    fn()
                except BaseException as e:   # SystemExit included
                    log(f"plugin {name} (stop): {type(e).__name__}: {e}")
            t = threading.Thread(target=run, name=f"grovy-stop-{name}", daemon=True)
            t.start()
            threads.append(t)
        end = time.monotonic() + timeout
        for t in threads:
            t.join(max(0.0, end - time.monotonic()))

    def warn(self, plugin, msg):
        self.warnings.setdefault(plugin, []).append(msg)
        log(f"plugin {plugin}: warning: {msg}")
        self._changed()

    def _changed(self):
        """plugin.list's watchers recompute (what is loaded, what failed, the warnings)."""
        objs = getattr(self.store, "objects", None)
        if objs is not None:
            objs.invalidate("plugin")

    def listing(self):
        """The plugins: loaded ones with their commands and warnings, then the ones that failed, and why."""
        reg = getattr(self.store, "registry", None)
        cmds = {}
        for n in (reg.names() if reg else []):
            c = reg.get(n)
            if c is not None and c.owner.startswith("plugin:"):
                cmds.setdefault(c.owner[len("plugin:"):], []).append(n)
        return ([{"name": n, "state": "loaded", "commands": cmds.get(n, []), "warnings": list(self.warnings.get(n, []))}
                 for n in self.loaded] +
                [{"name": n, "state": "failed", "error": why, "commands": [], "warnings": []}
                 for n, why in sorted(self.failed.items())])

    def emit(self, event, *args):
        """Called by Store, often under its lock: only queues, never waits."""
        if not self.handlers[event]:
            return
        try:
            # with the causation chain of what emitted it (a rule's action): what the handler does carries it on
            self.q.put_nowait((event, copy.deepcopy(args), objects.current_cause()))
        except queue.Full:
            self.dropped += 1
            if self.dropped in (1, 100) or self.dropped % 1000 == 0:
                log(f"plugins are too slow: {self.dropped} events dropped so far")
        except Exception as e:   # never let passing it on break the state change that emitted it
            log(f"plugins: couldn't pass on {event}: {type(e).__name__}: {e}")

    def _run(self):
        while True:
            event, args, cause = self.q.get()
            for name, fn in list(self.handlers[event]):
                try:
                    with objects.caused_by(cause):
                        fn(*args)
                except BaseException as e:   # SystemExit included: the worker must outlive any plugin
                    log(f"plugin {name} ({event}): {type(e).__name__}: {e}")

    def _take(self, key):
        """A slot for a run: key None is the user's (any free slot), else another caller's (not the USER_RESERVED
        ones, and at most OTHER_PER_CALLER for that caller). An error message, or None once taken."""
        with self.slot_lock:
            # grovy itself (a watch's recompute) isn't capped per caller: its own pool bounds it (objects.POOL)
            if key is not None and (self.others >= ROUTES_RUNNING - USER_RESERVED
                                    or (key != GROVY_KEY and self.per_caller.get(key, 0) >= OTHER_PER_CALLER)):
                return (f"{BUSY} of this caller are still running (at most {OTHER_PER_CALLER}, and "
                        f"{USER_RESERVED} are kept for the phone)")
            if not self.running.acquire(blocking=False):
                return f"{BUSY} are still running (at most {ROUTES_RUNNING})"
            if key is not None:
                self.others += 1
                self.per_caller[key] = self.per_caller.get(key, 0) + 1
        return None

    def _give(self, key):
        with self.slot_lock:
            self.running.release()
            if key is not None:
                self.others -= 1
                n = self.per_caller.get(key, 1) - 1
                if n:
                    self.per_caller[key] = n
                else:
                    self.per_caller.pop(key, None)

    def _bounded(self, plugin, label, fn, *args, caller=None):
        """Run fn(*args) on a thread of its own with the route deadline, in one of the ROUTES_RUNNING slots, so one
        that never returns costs a thread, not one of the server's connection slots. caller: who asks (None or the
        user: the phone; anyone else gets the slots left after USER_RESERVED, OTHER_PER_CALLER at most). Returns
        ("ok", its result), ("exc", what it raised), or (503 | 504, why)."""
        key = None if caller is None or caller.is_user else _slot_key(caller)
        why = self._take(key)
        if why:
            return 503, why
        out = {}
        # the causation chain (a thread-local) goes with it: what a rule's action makes a plugin do keeps the loop bound
        cause = objects.current_cause() or (getattr(caller, "cause", None) if caller is not None else None)

        def run():
            try:
                with objects.caused_by(cause):
                    out["res"] = fn(*args)
            except BaseException as e:   # SystemExit included: a plugin must never stop the daemon
                out["exc"] = e
            finally:
                self._give(key)

        t = threading.Thread(target=run, name=f"grovy-{label}-{plugin}", daemon=True)
        try:
            t.start()
        except RuntimeError as e:   # no thread to run it: give the slot back
            self._give(key)
            return 503, f"can't run plugin {plugin} now: {e}"
        t.join(ROUTE_TIMEOUT)
        if t.is_alive():
            return 504, f"plugin {plugin} didn't answer in {ROUTE_TIMEOUT}s"
        if "exc" in out:
            return "exc", out["exc"]
        return "ok", out.get("res")

    def handle(self, method, plugin, path, query, body):
        """An /api/x/PLUGIN/PATH request. Returns (status, body): the JSON bytes to send, or an error dict. The route
        runs on a thread of its own with a deadline (_bounded)."""
        fn = self.routes.get((plugin, method, path))
        if fn is None:
            return 404, {"error": "not found"}
        kind, res = self._bounded(plugin, "route", fn, Request(method, path, query, body))
        if kind == 504:
            log(f"plugin {plugin} ({method} {path}): no answer after {ROUTE_TIMEOUT}s")
        if kind in (503, 504):
            return kind, {"error": res}
        if kind == "exc":
            err = f"{type(res).__name__}: {res}"
            log(f"plugin {plugin} ({method} {path}): {err}")
            return 500, {"error": f"plugin {plugin} failed: {err}"}
        code = 200
        if (isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], int) and not isinstance(res[0], bool)
                and 100 <= res[0] <= 599):   # (status, value); other tuples are data
            code, res = res
            if code < 200 or code in (204, 304):   # statuses that can't carry the JSON body
                return 500, {"error": f"plugin {plugin} answered status {code}, which can't carry an answer"}
        try:   # encoded here, once, exactly as sent: no NaN (JSON.parse rejects it), no lone surrogates
            body = json.dumps(res, ensure_ascii=False, allow_nan=False).encode()
        except (TypeError, ValueError) as e:   # UnicodeEncodeError is a ValueError
            log(f"plugin {plugin} ({method} {path}): answer is not JSON: {e}")
            return 500, {"error": f"plugin {plugin} answered something that isn't JSON"}
        if len(body) > ANSWER_MAX:
            return 500, {"error": f"plugin {plugin} answered more than {ANSWER_MAX // 1048576} MB"}
        return code, body

    def command(self, plugin, args, session, cwd):
        """A `grovy x PLUGIN ...` call forwarded from the CLI. Returns (status, {"out": text}) or (status, {"error": ..}).
        Runs like a route (_bounded): the same deadline and slots."""
        fn = self.commands.get(plugin)
        if fn is None:
            have = ", ".join(sorted(self.commands)) or "none"
            return 404, {"error": f"no plugin command {plugin!r} (plugins offering one: {have})"}
        caller = registry.Caller("session", session) if session else registry.Caller("local")
        caller.cwd = cwd if isinstance(cwd, str) else None

        def check(name, cargs):
            full = name if isinstance(name, str) and name.startswith(plugin + ".") else f"{plugin}.{name}"
            reg = self.store.registry
            if cargs is not None:
                return reg.gate(self.store, caller, full, cargs, ask=False)
            d, why = reg.decide(self.store, caller, full, [])
            if d != "allow":
                raise CmdError("denied", f"{full}: not allowed for {caller.describe()} ({why})" + (
                    ", and `grovy x` can't wait for your OK: use the command" if d == "ask" else ""))
        kind, res = self._bounded(plugin, "cmd", fn, Cmd(args, session, cwd, check), caller=caller)
        if kind == "exc" and isinstance(res, CmdError):   # cmd.check refused it
            return res.http_status, {"error": res.message}
        if kind == 504:
            log(f"plugin {plugin} (command): no answer after {ROUTE_TIMEOUT}s")
        if kind in (503, 504):
            return kind, {"error": res}
        if kind == "exc":
            err = f"{type(res).__name__}: {res}"
            log(f"plugin {plugin} (command): {err}")
            return 500, {"error": f"plugin {plugin} failed: {err}"}
        code = 200
        if (isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], int) and not isinstance(res[0], bool)):
            code, res = res
        if res is None:
            res = ""
        if not isinstance(res, str):
            log(f"plugin {plugin} (command): answer is not text")
            return 500, {"error": f"plugin {plugin} answered something that isn't text"}
        if len(res.encode("utf-8", "surrogatepass")) > ANSWER_MAX:
            return 500, {"error": f"plugin {plugin} answered more than {ANSWER_MAX // 1048576} MB"}
        return code, {"out": res}

    def _called(self, plugin, name, kind, res):
        """A command's or domain type's _bounded outcome: its result, or the CmdError it becomes."""
        if kind == 504:
            log(f"plugin {plugin} ({name}): no answer after {ROUTE_TIMEOUT}s")
        if kind in (503, 504):
            raise CmdError("unavailable", res)
        if kind == "exc":
            if isinstance(res, CmdError):
                raise res
            err = f"{type(res).__name__}: {res}"
            log(f"plugin {plugin} ({name}): {err}")
            raise CmdError("failed", f"plugin {plugin} failed: {err}")
        return res

    def run_command(self, plugin, name, fn, call, returns):
        """A plugin's command (Api.define), called by the registry: fn(PluginCall) like a route (_bounded), never under
        Store's lock; its answer checked (_answer). Raises CmdError."""
        pc = PluginCall(call, time.monotonic() + ROUTE_TIMEOUT)
        return _answer(plugin, name, self._called(plugin, name, *self._bounded(plugin, "call", fn, pc, caller=call.caller)), returns)

    def run_type(self, plugin, name, resolve, value, call):
        pc = PluginCall(call, time.monotonic() + ROUTE_TIMEOUT)
        res = self._called(plugin, name, *self._bounded(plugin, "type", resolve, value, pc, caller=call.caller))
        try:
            json.dumps(res, allow_nan=False)
        except (TypeError, ValueError):
            raise CmdError("failed", f"plugin {plugin}: resolving {name} gave something that isn't JSON")
        return res

    def run_complete(self, plugin, complete, prefix, call):
        pc = PluginCall(call, time.monotonic() + ROUTE_TIMEOUT)
        kind, res = self._bounded(plugin, "complete", complete, prefix, pc, caller=call.caller)
        return [x for x in res if isinstance(x, str)] if kind == "ok" and isinstance(res, (list, tuple)) else []

    def download_entry(self, token):
        """The file offered under TOKEN (a copy), or None: grovyd serves it as a download at /xfile/TOKEN.
        The owning plugin name is internal bookkeeping (for rollback) and left out."""
        with self.dl_lock:
            e = self.downloads.get(token)
            return {"path": e["path"], "name": e["name"], "session": e["session"]} if e else None
