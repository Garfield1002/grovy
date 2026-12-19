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
import traceback

from . import appearance, core

NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ROUTE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}(/[A-Za-z0-9][A-Za-z0-9_.-]{0,63}){0,3}")
EVENTS = ("event", "state", "notify")
QUEUE_MAX = 1000
SETUP_TIMEOUT = 10        # seconds for one plugin's setup(); past that it is skipped (and its thread left behind)
ROUTE_TIMEOUT = 30        # seconds a route (or a `grovy x` command) may take before it gets 504
ROUTES_RUNNING = 8        # routes/commands running at once (hung ones included); more get 503, so they can't use up the server
ANSWER_MAX = 4 * 1024 * 1024
DOWNLOADS_MAX = 4000      # file offers kept at once (grovy.download); the oldest are dropped past this
BUILTIN_DIR = os.path.join(core.HERE, "plugins")


def log(msg):
    print(f"grovyd: {msg}", file=sys.stderr, flush=True)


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

    def session_flag(self, key, flag):
        """grovy.session_flag("chrome", "--chrome"): a page extension's grovy.newSessionOption("chrome", ...) tick
        starts the new session with this claude flag (remembered with it, so resume/Update keep it). Only a flag a
        plugin registered here can be asked for: the page can't pass claude arbitrary ones. Inside setup()."""
        if not isinstance(key, str) or not isinstance(flag, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", key) \
                or not re.fullmatch(r"--[a-z][a-z-]{0,40}", flag):
            raise ValueError("grovy.session_flag(key, flag): key like 'chrome', flag like '--chrome' (no value)")
        def add():
            if key in self._host.session_flags:
                raise ValueError(f"grovy.session_flag: {key!r} is already registered by another plugin")
            self._host.session_flags[key] = flag
        self._register("session_flag", add)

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
        code, res = self._host.store.enqueue(session, text, False)   # not under the lock: it may ask an SDK runner (a socket round trip)
        with self._host.store.lock:
            return code, copy.deepcopy(res)

    def stop_if_quiet(self, session, seconds, why="stopped while idle"):
        """Stop a session (its conversation stays resumable) only if, at this moment, it is idle or in error, has no
        background work, no request waiting for an answer and no prompt in flight, and has been quiet for `seconds`.
        Returns (status, message); 409 means it was left alone."""
        self._alive("stop_if_quiet")
        return self._host.store.stop_if_quiet(session, seconds, str(why)[:200])

    def conversation(self, session):
        """A local session's Claude conversation: {id, path, cwd} (path: its transcript file, which Claude owns: read
        it, never change it; cwd: the folder the session was started in, where Claude files the conversation, not
        wherever Claude has `cd`'d since), or None until Claude has said something there, once the session has ended,
        and for another computer's session."""
        self._alive("conversation")
        with self._host.store.lock:
            s = self._host.store.sessions.get(session)
            folder = s and (s.get("start_cwd") or s.get("cwd"))
            if not s or not s.get("transcript") or not folder:
                return None
            return {"id": s.get("claude_session_id"), "path": s["transcript"], "cwd": folder}

    def start_session(self, name, folder, resume=None, like=None, kind=None):
        """Start a session in `folder` (one of trusted_projects()), as ＋ → New session does. resume: the id of a saved
        conversation of that folder to continue (it must be in the folder's Claude project dir). like: another session
        whose model, "ask before running tools" and registered session flags (`grovy.session_flag`) it keeps (other permission modes are not carried over: the new
        session asks nothing it wasn't asked to, never less) and its backend. kind: "sdk" or "tui" (headless
        claude, or its terminal UI); default: like's, else "sdk". (status, message)"""
        self._alive("start_session")
        from . import sessions   # here, not at the top: a trunk-only daemon loads plugins but no session module
        args = (sessions.registry().get(like) or {}).get("args") if like else None
        args = [a for a in args if isinstance(a, str)] if isinstance(args, list) else []

        def flag(f):
            return args[args.index(f) + 1] if f in args[:-1] else None
        if kind is None:
            kind = sessions.kind_of(sessions.registry().get(like)) if like else "sdk"
        keep = [k for k, f in self._host.session_flags.items() if f in args]   # the like session's plugin-registered flags
        return self._host.store.create(name, folder, flag("--permission-mode") == "default", resume=resume,
                                       model=flag("--model"), kind=kind, **({"options": keep} if keep else {}))

    def setting(self, key):
        """The value of one of this machine's settings (grovylib/settings.py: e.g. "idle.minutes"), the same one
        ⚙ → Machines shows and other machines may change. KeyError for an unknown key."""
        self._alive("setting")
        from . import settings
        return settings.get(key)

    def set_setting(self, key, value):
        """Change one of this machine's settings, validated as from ⚙ → Machines. (status, body)."""
        self._alive("set_setting")
        from . import settings
        return settings.apply({"key": key, "value": value}, core.trunk_only())

    def extension_on(self, name):
        """Whether the page extension NAME is switched on in ⚙ → Extensions (some start off). For a plugin that
        belongs to an extension and should do nothing while it is off."""
        self._alive("extension_on")
        return name not in appearance.extensions_off()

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

    def start_issue(self, folder, text, start=None, name=None, note=None, ask=False, claude_args=None, kind="sdk"):
        """Start an issue owned by this plugin, like ＋ → New issue: a session in a new git worktree of `folder` (one
        of projects()), whose first message is `text`. start: a full commit hash to branch from (it must already be in
        that repository; default: the tip of its default branch). name: the session/branch name to start from
        (lowercase, digits, -). note: what Claude is told at SessionStart instead of grovy's issue note. The phone
        doesn't offer Finish issue for it: the plugin ends it with close_issue(). ask=True: Claude asks before acting
        (permission mode "default", whatever the user's own default is). claude_args: more arguments for claude (kept
        for a resume). kind: "sdk" (default) or "tui". Returns (status, {name} or error)."""
        self._alive("start_issue")
        code, res = self._host.store.create_issue(folder, text, ask is True, start=start, stem=name, note=note,
                                                  tag=self.name, extra=list(claude_args) if claude_args else None, kind=kind)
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

    def publish(self):
        """Tell every open page to fetch the session list again (what a state change does), e.g. after your own
        data that a page shows next to it has changed. Does nothing on a headless graft: it has no page, and its trunk
        would take the nameless message for a reason to refetch and redraw everything."""
        self._alive("publish")
        if core.graft() and os.environ.get("GROVY_GRAFT_UI") != "1":
            return
        self._host.store.publish(None)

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


class Request:
    def __init__(self, method, path, query, body):
        self.method, self.path, self.query, self.body = method, path, query, body


class Cmd:
    def __init__(self, args, session, cwd):
        self.args = [str(a) for a in args] if isinstance(args, list) else []
        self.session = session if isinstance(session, str) else None
        self.cwd = cwd if isinstance(cwd, str) else None


class Plugins:
    def __init__(self, store, folder=None, builtin=None, only=None):
        self.store = store
        self.folder = folder or os.path.join(core.config_dir(), "plugins")
        self.only = only   # a trunk-only daemon loads just these built-ins, never the user's (they act on local sessions)
        self.builtin = builtin   # grovyd passes BUILTIN_DIR; None loads only the user's (as the tests do)
        self.handlers = {e: [] for e in EVENTS}
        self.routes = {}
        self.session_flags = {}     # key -> claude flag, from grovy.session_flag (what ＋ → New session's options may add)
        self.commands = {}          # plugin name -> its `grovy x` handler
        self.downloads = {}         # token -> {path, name, session}: files offered with grovy.download (served by grovyd)
        self.loaded, self.failed = [], {}
        self.q = queue.Queue(maxsize=QUEUE_MAX)
        self.dropped = 0
        self.thread = None
        self.running = threading.BoundedSemaphore(ROUTES_RUNNING)
        self.reg_lock = threading.Lock()
        self.dl_lock = threading.Lock()

    def load(self):
        if core.env("PLUGINS", "1") == "0":
            return self
        mine = {} if self.only else _scripts(self.folder)
        # built-in ones first (unless replaced by one of the user's), then the user's, each in file-name order
        builtin = {f: p for f, p in (_scripts(self.builtin) if self.builtin else {}).items()
                   if self.only is None or f[:-3] in self.only}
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
        if any(self.handlers.values()):
            self.thread = threading.Thread(target=self._run, name="grovy-plugins", daemon=True)
            self.thread.start()
        return self

    def _setup(self, name, modname, path):
        """Import one plugin and run its setup() on a thread of its own, with a deadline. Returns an error or None.
        A plugin that fails is removed whole: what it registered, and its module."""
        api = Api(self, name)
        before = ({e: list(h) for e, h in self.handlers.items()}, dict(self.routes), dict(self.commands), dict(self.session_flags))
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
                api._dead = True
                self.handlers, self.routes, self.commands, self.session_flags = before
                with self.dl_lock:   # download() bypasses reg_lock, so its offers aren't in `before`: drop this plugin's
                    self.downloads = {t: e for t, e in self.downloads.items() if e.get("plugin") != name}
                sys.modules.pop(modname, None)
        return err

    def emit(self, event, *args, skip=()):
        """Called by Store, often under its lock: only queues, never waits. `skip`: plugin names that don't get it."""
        if not self.handlers[event]:
            return
        try:
            self.q.put_nowait((event, copy.deepcopy(args), skip))
        except queue.Full:
            self.dropped += 1
            if self.dropped in (1, 100) or self.dropped % 1000 == 0:
                log(f"plugins are too slow: {self.dropped} events dropped so far")
        except Exception as e:   # never let passing it on break the state change that emitted it
            log(f"plugins: couldn't pass on {event}: {type(e).__name__}: {e}")

    def _run(self):
        while True:
            event, args, skip = self.q.get()
            for name, fn in list(self.handlers[event]):
                if name in skip:
                    continue
                try:
                    fn(*args)
                except BaseException as e:   # SystemExit included: the worker must outlive any plugin
                    log(f"plugin {name} ({event}): {type(e).__name__}: {e}")

    def handle(self, method, plugin, path, query, body):
        """An /api/x/PLUGIN/PATH request. Returns (status, body): the JSON bytes to send, or an error dict. The route runs on a thread of its own with
        a deadline, so one that never returns costs a thread, not one of the server's connection slots."""
        fn = self.routes.get((plugin, method, path))
        if fn is None:
            if plugin not in self.loaded:   # not this route: the plugin itself isn't loaded on this machine
                return 404, {"error": f"no plugin {plugin!r} is loaded here", "code": "no-plugin"}
            return 404, {"error": "not found"}
        if not self.running.acquire(blocking=False):
            return 503, {"error": f"too many plugin requests are still running (at most {ROUTES_RUNNING})"}
        out = {}

        def run():
            try:
                out["res"] = fn(Request(method, path, query, body))
            except BaseException as e:
                out["err"] = f"{type(e).__name__}: {e}"
            finally:
                self.running.release()

        t = threading.Thread(target=run, name=f"grovy-route-{plugin}", daemon=True)
        try:
            t.start()
        except RuntimeError as e:   # no thread to run it: give the slot back
            self.running.release()
            return 503, {"error": f"can't run plugin {plugin} now: {e}"}
        t.join(ROUTE_TIMEOUT)
        if t.is_alive():
            log(f"plugin {plugin} ({method} {path}): no answer after {ROUTE_TIMEOUT}s")
            return 504, {"error": f"plugin {plugin} didn't answer in {ROUTE_TIMEOUT}s"}
        if "err" in out:
            log(f"plugin {plugin} ({method} {path}): {out['err']}")
            return 500, {"error": f"plugin {plugin} failed: {out['err']}"}
        res, code = out.get("res"), 200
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
        Runs on a thread of its own with the route deadline and shares the route slots, so a hung command can't take
        over the server any more than a hung route can."""
        fn = self.commands.get(plugin)
        if fn is None:
            have = ", ".join(sorted(self.commands)) or "none"
            return 404, {"error": f"no plugin command {plugin!r} (plugins offering one: {have})"}
        if not self.running.acquire(blocking=False):
            return 503, {"error": f"too many plugin requests are still running (at most {ROUTES_RUNNING})"}
        out = {}

        def run():
            try:
                out["res"] = fn(Cmd(args, session, cwd))
            except BaseException as e:
                out["err"] = f"{type(e).__name__}: {e}"
            finally:
                self.running.release()

        t = threading.Thread(target=run, name=f"grovy-cmd-{plugin}", daemon=True)
        try:
            t.start()
        except RuntimeError as e:
            self.running.release()
            return 503, {"error": f"can't run plugin {plugin} now: {e}"}
        t.join(ROUTE_TIMEOUT)
        if t.is_alive():
            log(f"plugin {plugin} (command): no answer after {ROUTE_TIMEOUT}s")
            return 504, {"error": f"plugin {plugin} didn't answer in {ROUTE_TIMEOUT}s"}
        if "err" in out:
            log(f"plugin {plugin} (command): {out['err']}")
            return 500, {"error": f"plugin {plugin} failed: {out['err']}"}
        res, code = out.get("res"), 200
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

    def download_entry(self, token):
        """The file offered under TOKEN (a copy), or None: grovyd serves it as a download at /xfile/TOKEN.
        The owning plugin name is internal bookkeeping (for rollback) and left out."""
        with self.dl_lock:
            e = self.downloads.get(token)
            return {"path": e["path"], "name": e["name"], "session": e["session"]} if e else None
