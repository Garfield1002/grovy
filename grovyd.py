"""grovyd - the grovy daemon: session state from hooks, web UI, permission decisions, prompt queue.

Listeners:
  * a Unix socket (state dir, mode 0600) for your terminal's CLI, and for sessions started before they had their own
  * one Unix socket per session ($STATE/s/NAME.sock, SessionSocks): its hooks and CLI; whatever arrives there is that
    session's (DESIGN.md, "Commands")
  * an HTTP server (default 127.0.0.1) for the browser: JSON API + SSE + index.html

One RLock guards all in-memory state. Nothing here is the parent of a Claude process.
"""
import base64
import hashlib
import hmac
import http.client
import http.server
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import socketserver
import ssl
import stat
import subprocess
import sys
import threading
import time
import types
from collections import deque
from html import escape as html_escape
from urllib.parse import urlsplit, parse_qs, quote, unquote

from grovylib import appearance, claude, client, commands, core, grants, identity, newproject, notify, oom, pages, peercmds, peers, plugins, projects, corecmds, registry, routecmds, rules, terminal, tls, tmuxctl, update, watches, widgets
from grovylib.store import Store


MAX_BODY = 256 * 1024


SSE_PER_CLIENT = 4  # live-update streams kept per client IP (older ones are closed)
WATCH_PER_CLIENT = 16   # /api/watch streams kept per client IP (older ones are ended)
HUB_WATCHES = 256       # /api/peer/watch streams hubs may hold here in all (each caps its own callers itself)
HUB_USER_RESERVE = 32   # ... of which this many only for the user's (a hub's sessions can't take them all)
HUB_PER_CALLER = 64     # ... and one forwarded caller at most this many (its oldest end first)


RECONCILE_EVERY = 10
STEPS_EVERY = 1        # seconds between reads of working sessions' transcripts


# What a caller other than the user may send on a socket: commands (`cmd`, through the dispatcher and its grants) and
# these older messages, each checked as the command it does where there is one (SockHandler.handle). Nothing else is
# reachable: a new message type is refused to sessions until it is added here (docs/commands.md, "Authority").
SESSION_MESSAGES = frozenset({
    "cmd",          # a command: registry.call, with the caller's grants
    "hook",         # the session's own hook events (another session's are dropped)
    "statusline",   # the session's own status line
    "status",       # `grovy ls`: checked as session.list
    "refresh",      # "look at tmux again": changes nothing by itself
    "peers",        # `grovy peer ls`: the other machines' status
    "rename",       # checked as session.rename
    "page",         # publish / ls / rm: checked as page.new / page.list / page.remove
    "live",         # live cards (`grovy note`, `progress`, `tail`, `show`)
    "plugin",       # `grovy x PLUGIN ...`: the plugin is told the caller's own session
    "watch",        # follow a watch (objects.py): authorized like its read command, re-checked on every message
})


class SockHandler(socketserver.StreamRequestHandler):
    def _caller(self, store):
        """Who is on the other end: a session's own socket is that session, whatever its messages say; on the
        shared socket, worked out from the calling process (grovylib/identity.py)."""
        own = getattr(self.server, "session_name", None)
        if own:
            return registry.Caller("session", store._canon(own), via="session-socket")
        return identity.main_socket_caller(self.connection, store)

    def _own(self, store, caller, name):
        """The session a hook or status line message from `caller` may be about. A session (its own socket, or found
        by its process on the shared one) only its own (a renamed session's old name counts). A caller that couldn't
        be identified (tmux not answering, a hook that sent and exited before its process was looked up, no
        SO_PEERCRED): the name it gives, as before sessions had sockets, so the phone doesn't go blind; a same-UID
        process spoofing it is the documented limit. None: drop it."""
        if caller.principal == "session":
            if name is None or (core.valid_name(name) and store._canon(name) == caller.session):
                return caller.session
            return None
        return name if core.valid_name(name) else None

    def _gate(self, store, caller, name, args):
        """None if `caller` may do what command `name` does with `args`, else why not. No asking here: the older
        clients wait a second or two, so a grant's "ask" refuses (use the command form, which can wait)."""
        try:
            store.registry.gate(store, caller, name, args, ask=False)
        except registry.CmdError as e:
            return e.message
        return None

    def handle(self):
        store = self.server.store
        caller = self._caller(store)   # first: the calling process is surely there before it has sent anything
        rt = getattr(self.server, "read_timeout", None)   # a session's own socket: its request line in time
        try:
            if rt:
                self.connection.settimeout(rt)
            line = self.rfile.readline(8 * pages.PAGE_MAX)   # a page's HTML, JSON-escaped
            if rt:
                self.connection.settimeout(None)
            msg = json.loads(line)
        except (ValueError, OSError, RecursionError):
            return
        if not isinstance(msg, dict):
            return
        t = msg.get("type")
        args = msg.get("args") if isinstance(msg.get("args"), dict) else {}
        wait = args.get("wait")
        long_lived = t == "watch" or (t == "cmd" and isinstance(wait, (int, float)) and not isinstance(wait, bool)
                                      and wait > 0)
        long_slots = getattr(self.server, "long_slots", None)
        if long_lived and long_slots is not None:
            if not long_slots.acquire(blocking=False):
                try:
                    self._reply({"error": {"code": "unavailable", "message": "too many watches and waiting reads on "
                                           "this socket at once: close some (short messages always have room)"}})
                except OSError:
                    pass
                return
            try:
                return self._handle(store, caller, msg, t)
            finally:
                long_slots.release()
        return self._handle(store, caller, msg, t)

    def _handle(self, store, caller, msg, t):
        if caller.principal == "local" and core.valid_name(msg.get("session")):
            caller.claimed = msg["session"]   # what `self` means for it, never who it is
        if not caller.is_user and t not in SESSION_MESSAGES:
            try:
                self._reply({"error": f"{t!r}: not something a session can send"})
            except OSError:
                pass
            return
        if t == "hook":
            name, payload = self._own(store, caller, msg.get("session") or msg.get("ccs")), msg.get("event")
            if not core.valid_name(name) or not isinstance(payload, dict):
                return
            if payload.get("hook_event_name") == "PermissionRequest":
                self._permission(store, name, payload)
            else:
                store.ingest(name, payload)
                if msg.get("want_steer"):   # the main agent's PostToolUse hook waits for this answer
                    steer = None
                    if payload.get("hook_event_name") == "PostToolUse" and not payload.get("agent_id"):
                        steer = store.take_steers(name)
                    try:
                        self._reply({"steer": steer})
                    except OSError:
                        pass   # the hook gave up waiting; the message was marked steered but may not have arrived
        elif t == "status":
            # The daemon's own facts always: cleanup, update, setup, doctor and `grovy url` need its pid, URL and
            # certificate, whatever the grants say. Only the session list is checked (as session.list).
            st = {"url": self.server.url, "tls": self.server.tls_cert, "claude": shutil.which(claude.claude_cmd()),
                  "pid": os.getpid(), "start_env": start_env()}
            why = None if caller.is_user else self._gate(store, caller, "session.list", {})
            if why:
                st["error"] = why
            else:
                st["sessions"] = {s["name"]: s for s in store.list_sessions()}
            self._reply(st)
        elif t == "refresh":
            store.reconcile()
        elif t == "peers":   # `grovy peer ls`
            self._reply(store.peers.status() if store.peers is not None else {"peers": [], "problems": []})
        elif t == "statusline":
            name = self._own(store, caller, msg.get("session"))
            if core.valid_name(name) and isinstance(msg.get("data"), dict):
                store.status(name, msg["data"])
        elif t == "rename":
            why = None if caller.is_user else self._gate(store, caller, "session.rename",
                                                         {"session": msg.get("old"), "name": msg.get("new")})
            if not why and not caller.is_user and isinstance(msg.get("new"), str) and msg.get("new") != msg.get("old"):
                try:   # (as session.rename: a name grants.json has rules for is yours to give)
                    routecmds.section_free(msg["new"], "rename")
                except registry.CmdError as e:
                    why = e.message
            code, res = (403, why) if why else store.rename(str(msg.get("old", "")), msg.get("new"))
            self._reply({"ok": res} if code == 200 else {"error": res})
        elif t == "live":
            # a session's cards go to its own view only; a local caller's where it says
            target = caller.session if caller.principal == "session" else (msg.get("session") or caller.self_name)
            code, res = store.live_update(str(target or ""), msg.get("key"), msg.get("spec"),
                                          msg.get("status", "running"), msg.get("message"))
            try:   # the client may not wait for the answer
                self._reply({"ok": res} if code == 200 else {"error": res})
            except OSError:
                pass
        elif t == "page":
            op, session = msg.get("op"), str(msg.get("session") or "")
            if not session and caller.principal == "session" and op != "ls":
                session = caller.session
            why = None
            if not caller.is_user:
                why = self._gate(store, caller, *{
                    "publish": ("page.new", {"session": session, "name": msg.get("name"), "html": msg.get("html"),
                                             **({"title": msg["title"]} if msg.get("title") is not None else {})}),
                    "ls": ("page.list", {"session": session} if session else {}),
                    "rm": ("page.remove", {"page": f"{session}/{msg.get('name')}"}),
                }.get(op, ("page.list", {})))
            if why:
                code, res = 403, why
            elif op == "publish":
                code, res = store.publish_page(session, msg.get("name"), msg.get("title"), msg.get("html"))
                if code == 200:
                    res = corecmds.public_page(res)
                    res["url"] = (self.server.url or "").rstrip("/") + "/p/" + res["id"]
            elif op == "ls":   # whether each is shared, never its link's secret: only the phone shares
                code, res = 200, [corecmds.public_page(p) for p in store.list_pages(session or None)]
            elif op == "rm":   # sharing is deliberately not here: only the phone (a person) can share a page
                pid = next((p["id"] for p in store.list_pages(session) if p["name"] == msg.get("name")), None)
                code, res = store.delete_page(pid, session) if pid else (404, "no such page in this session")
            else:
                code, res = 400, "unknown page op"
            self._reply({"ok": res} if code == 200 else {"error": res})
        elif t == "cmd":   # a command (grovylib/registry.py): `grovy call`, `grovy NOUN VERB`, grovy.call in scripts
            self._cmd(store, msg, caller)
        elif t == "watch":   # follow a watch (grovylib/objects.py): `grovy watch`, grovy.watch in scripts
            self._watch(store, msg, caller)
        elif t == "plugin":   # `grovy x PLUGIN ...` run inside a session; the plugin answers with text to print
            plugin = str(msg.get("plugin") or "")
            if store.plugins is None:
                self._reply({"error": "plugins are still loading; try again in a moment" if plugins_on()
                             else "plugins are off (GROVY_PLUGINS=0)"})
            else:
                # the plugin is told who called: an identified session's name, never what a message says
                session = caller.session
                code, res = store.plugins.command(plugin, msg.get("args") or [], session, msg.get("cwd"))
                try:
                    self._reply(dict(res, code=code))
                except OSError:
                    pass   # the client stopped waiting

    def _reply(self, obj):
        self.wfile.write(json.dumps(obj).encode() + b"\n")
        self.wfile.flush()

    def _cmd(self, store, msg, caller):
        """One command over a socket, as `caller` (worked out from the socket, never from the message)."""
        caller.cwd = msg.get("cwd") if isinstance(msg.get("cwd"), str) else None
        t = msg.get("timeout")
        if isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0:
            caller.wait = max(1.0, min(float(t), 7 * 24 * 3600.0) - 1.0)   # answer before the caller gives up
        caller.conn = self.connection
        machine = msg.get("machine") if isinstance(msg.get("machine"), str) else None   # another machine's (peercmds)
        done, lock = [False], threading.Lock()
        if msg.get("progress") is True:   # the client reads interim lines: tell it when the call waits for your OK
            def on_ask(info):
                with lock:
                    if not done[0]:
                        try:
                            self._reply({"asking": info})
                        except OSError:
                            pass
            caller.on_ask = on_ask
        if msg.get("complete") is not None:   # tab completion / pickers for a domain type
            res = {"result": complete(store, str(msg["complete"]), str(msg.get("prefix") or ""), caller, machine)}
        else:
            try:
                res = {"result": store.registry.call(store, msg.get("name"), msg.get("args"), caller, machine=machine)}
            except registry.CmdError as e:
                res = e.to_json()
        with lock:
            done[0] = True   # (a plugin thread still holding this caller can't write after the answer)
        try:
            self._reply(res)
        except OSError:
            pass   # the caller stopped waiting (its own timeout)

    def _watch(self, store, msg, caller):
        """One JSON line per "changed" ({"version", "result"|"value"|"error"}), {"ping": 1} every 15s while nothing
        changes (so a caller that left is noticed), {"end": true} last. A refused watch: one {"error"} line. As
        `caller`, worked out from the socket like a command's (never from the message)."""
        caller.cwd = msg.get("cwd") if isinstance(msg.get("cwd"), str) else None
        try:
            sub = watches.subscribe(store, caller, msg.get("cmd"), msg.get("args"), msg.get("handle"),
                                    msg.get("min", 0), client=("socket", id(self)),   # (counted per connection)
                                    spec=msg.get("spec"), map=msg.get("map"), filter=msg.get("filter"),
                                    machine=msg.get("machine") if isinstance(msg.get("machine"), str) else None)
        except registry.CmdError as e:
            try:
                self._reply(e.to_json())
            except OSError:
                pass
            return
        try:
            while True:
                m = sub.next(timeout=15)
                self._reply(m if m is not None else {"ping": 1})
                if m is not None and m.get("end"):
                    break
        except OSError:
            pass   # the caller left
        finally:
            sub.close()

    def _permission(self, store, name, payload):
        p = store.open_permission(name, payload)
        reply = store.wait_permission(p, self.connection)
        try:
            self._reply(reply)
            store.complete_permission(p, delivered=True)
        except OSError as e:
            store.complete_permission(p, delivered=False, error=str(e))


def sub_caller_is_user(caller):
    return caller is None or caller.is_user


def complete(store, type_name, prefix, caller, machine=None):
    """Candidates for a domain type: this machine's, or (machine given, or a MACHINE: prefix) another's."""
    got = peercmds.complete(store, type_name, prefix, machine, caller)
    if got is not None:
        return got
    if machine is not None:
        return []
    if caller is not None and not caller.is_user and peercmds.listing_for(store, type_name) is not None \
            and not peercmds.may_complete(store, caller, type_name):
        return []   # names it may not list
    return store.registry.complete(store, type_name, prefix, caller)


def _fn_param(text):
    """A twig function from a query parameter: its core (a JSON array) or source."""
    if not text:
        return None
    from grovylib import fns
    return fns.as_core(text)   # a ["twig", ...] array is core; anything else is source


SLOT_WAIT = 60   # seconds a connection over a socket's cap waits for a free slot (hooks are never dropped for load)
# Of a socket's slots, how many may be held by long-lived connections (a watch, a stream.get that waits), so short
# ones (hooks, status lines, commands) always find room: a session can't blind its own hooks with watches.
LONG_SESSION, LONG_SHARED = 8, 32


class SockServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The shared socket. Like a session's own: a cap on connections at once (one over it waits for a slot, up to
    SLOT_WAIT, rather than being dropped) and READ_TIMEOUT to send the request line (only that: a PermissionRequest
    hook then waits as long as the user takes)."""
    daemon_threads = True
    tls_cert = None   # the certificate the HTTP side serves, for `grovy tls init` / `grovy url`
    MAX_CONNECTIONS = 128
    request_queue_size = 128   # the listen backlog: callers queued while the cap is reached
    read_timeout = 10

    def server_activate(self):
        super().server_activate()
        self.slots = threading.BoundedSemaphore(self.MAX_CONNECTIONS)
        self.long_slots = threading.BoundedSemaphore(LONG_SHARED)

    def process_request(self, request, client_address):
        if not self.slots.acquire(timeout=SLOT_WAIT):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class SessionSocks:
    """One listening socket per session (and per old name a renamed session still answers to), at
    core.session_sock_path(NAME), mode 0600. Whatever arrives on one is that session's: SockHandler with
    `server.session_name` set. Opened and closed by Store._sync_socks from sessions.json (each reconcile)."""

    MAX_CONNECTIONS = 32   # at once, per session socket: a session can't take the daemon's threads (more wait)
    READ_TIMEOUT = 10      # seconds to send its one request line

    def __init__(self, main, folder=None):
        self.main = main                   # the shared SockServer: store, url, tls_cert
        self.dir = folder or core.session_sock_dir()
        self.lock = threading.Lock()
        self.open = {}                     # name -> listening socket
        self.warned = False
        if self.dir and core.private_dir_ok(self.dir):
            try:   # left by a daemon that didn't stop cleanly (only one runs per state dir: serve() checks)
                for f in os.listdir(self.dir):
                    if f.endswith(".sock") and stat.S_ISSOCK(os.lstat(os.path.join(self.dir, f)).st_mode):
                        os.unlink(os.path.join(self.dir, f))
            except OSError:
                pass

    def path(self, name):
        return os.path.join(self.dir, name + ".sock")

    def ready(self):
        """The folder exists and is private (ours, 0700, not a symlink); otherwise no session sockets at all (the
        sessions use the shared one, which tells them apart by their process), said once in the log."""
        why = None
        if not self.dir:
            why = "no folder short enough for AF_UNIX (set XDG_RUNTIME_DIR, or use a shorter state dir)"
        else:
            try:
                os.makedirs(self.dir, mode=0o700, exist_ok=True)
            except OSError as e:
                why = str(e)
            if not why and not core.private_dir_ok(self.dir):
                why = f"{self.dir} isn't a private folder of ours (owner, mode 0700, no symlink)"
        if why and not self.warned:
            self.warned = True
            print(f"grovyd: no per-session sockets: {why}; sessions use the shared socket", file=sys.stderr, flush=True)
        return not why

    def sync(self, names):
        with self.lock:
            if not self.ready():
                names = ()
            for n in sorted(set(self.open) - set(names)):
                self._close(n)
            for n in sorted(set(names) - set(self.open)):
                try:
                    self._open(n)
                except OSError as e:
                    print(f"grovyd: can't open {n}'s socket: {e}", file=sys.stderr, flush=True)

    def close_all(self):
        with self.lock:
            for n in list(self.open):
                self._close(n)

    def _open(self, name):
        p = self.path(name)
        try:
            os.unlink(p)   # left by a daemon that didn't stop cleanly (serve() refuses to run twice)
        except FileNotFoundError:
            pass
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            s.bind(p)
        except OSError:
            s.close()
            raise
        finally:
            os.umask(old)
        s.listen(128)   # callers queue here while the cap is reached
        self.open[name] = s
        view = types.SimpleNamespace(store=self.main.store, session_name=name, read_timeout=self.READ_TIMEOUT,
                                     slots=threading.BoundedSemaphore(self.MAX_CONNECTIONS),
                                     long_slots=threading.BoundedSemaphore(LONG_SESSION),
                                     url=getattr(self.main, "url", None), tls_cert=getattr(self.main, "tls_cert", None))
        threading.Thread(target=self._accept, args=(s, view), name=f"grovy-sock-{name}", daemon=True).start()

    def _close(self, name):
        s = self.open.pop(name)
        try:
            s.shutdown(socket.SHUT_RDWR)   # wakes the accept() blocked on it
        except OSError:
            pass
        s.close()
        try:
            os.unlink(self.path(name))
        except OSError:
            pass

    @staticmethod
    def _accept(s, view):
        while True:
            try:
                conn, _ = s.accept()
            except OSError:
                return   # closed
            if not view.slots.acquire(timeout=SLOT_WAIT):   # at the cap: wait for a slot (never drop a hook)
                conn.close()
                continue
            threading.Thread(target=SessionSocks._serve, args=(conn, view), daemon=True).start()

    @staticmethod
    def _serve(conn, view):
        try:
            SockHandler(conn, "", view)
        except Exception as e:
            print(f"grovyd: {view.session_name}'s socket: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        finally:
            view.slots.release()
            try:
                conn.close()
            except OSError:
                pass


INDEX_PATH = os.path.join(core.HERE, "index.html")


EXTENSIONS_DIR = os.path.join(core.HERE, "extensions")


def custom_path(name):
    return os.path.join(core.config_dir(), name)


def builtin_extensions():
    """Paths of grovy's own extensions, in load order (by file name)."""
    try:
        return [os.path.join(EXTENSIONS_DIR, f) for f in sorted(os.listdir(EXTENSIONS_DIR)) if f.endswith(".js")]
    except OSError:
        return []


def custom_file(name):
    """The user's custom.css or custom.js (see appearance.page_file)."""
    return appearance.page_file(custom_path(name), appearance.CUSTOM[name])


ASSETS_DIR = os.path.join(core.HERE, "assets")


# Public static files: an allowlist, never a path from the request.
ASSETS = {"icon-64.png": "image/png", "icon-180.png": "image/png", "icon-192.png": "image/png",
          "icon-512.png": "image/png", "badge-96.png": "image/png", "backdrop.svg": "image/svg+xml"}


SW_PATH = os.path.join(core.HERE, "sw.js")
MANIFEST = json.dumps({
    "id": "/", "scope": "/", "name": "grovy", "short_name": "grovy", "start_url": "/", "display": "standalone",
    "description": "Your Claude Code sessions",
    "background_color": "#161615", "theme_color": "#161615",
    "icons": [{"src": "/assets/icon-192.png", "sizes": "192x192", "type": "image/png"},
              {"src": "/assets/icon-512.png", "sizes": "512x512", "type": "image/png"}]}).encode()


def load_index():
    with open(INDEX_PATH, "rb") as f:   # LF, as the browser sees it (a CR LF checkout would break the hash)
        html = f.read().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    scripts = re.findall(rb"<script>(.*?)</script>", html, re.S)   # grovy's own script (taken before anything is added)
    # what ⚙ → Extensions turned off, read by the page before its extensions start
    off = html_escape(json.dumps(appearance.extensions_off())).encode()
    html = html.replace(b"</head>", b'<meta name="grovy-off" content="' + off + b'">\n</head>', 1)
    theme = appearance.current_theme()
    html = html.replace(b"</head>", b'<meta name="grovy-theme" content="'
                        + html_escape(json.dumps({"theme": theme, "themes": appearance.themes()})).encode() + b'">\n</head>', 1)
    # the widget types' schemas (grovylib/widgets.py): the page checks each ```widget block before its renderer
    wsch = html_escape(json.dumps(widgets.page_meta(), separators=(",", ":"))).encode()
    html = html.replace(b"</head>", b'<meta name="grovy-widgets" content="' + wsch + b'">\n</head>', 1)
    css = custom_file("custom.css")
    if css:   # after the built-in styles, so the same selectors and tokens override them
        html = html.replace(b"</style>", b"</style>\n<style id=\"custom-css\">\n" + css + b"\n</style>", 1)
    css = appearance.theme_css(theme)
    if css:   # right after the built-in styles too, so before custom.css, which keeps the last word
        html = html.replace(b"</style>", b"</style>\n<style id=\"theme-css\">\n" + css + b"\n</style>", 1)
    # After grovy's script, which starts the page only once it is all parsed: built-in extensions, then custom.js.
    added = [b"\n" + js + b"\n" for js in [appearance.page_file(p, appearance.CUSTOM["custom.js"]) for p in builtin_extensions()]
             + [custom_file("custom.js")] if js]
    if added:
        i = html.rindex(b"</script>") + len(b"</script>")
        html = html[:i] + b"".join(b"\n<script>" + js + b"</script>" for js in added) + html[i:]
    # Hashes of exactly the blocks above, never a pattern match over the assembled page (custom.css text such as
    # "<script>" in a comment would otherwise shift what gets hashed).
    hashes = " ".join("'sha256-%s'" % base64.b64encode(hashlib.sha256(s).digest()).decode() for s in scripts + added)
    csp = (f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline'; connect-src 'self'; "
           "img-src 'self' data:; frame-src 'self'; manifest-src 'self'; worker-src 'self'; base-uri 'none'; "
           "form-action 'none'; "
           "frame-ancestors 'none'")
    return html, csp


REQ_ID_RE = re.compile(r"[A-Za-z0-9-]{16,64}")
def plugins_on():
    return core.env("PLUGINS", "1") != "0"


PLUGIN_PATH = re.compile(r"/api/x/([a-z0-9][a-z0-9_-]{0,31})/(.+)")   # a plugin's own routes (grovylib/plugins.py)


HOST_PAGE = (b"<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
             b"<title>grovy</title><body style='font:16px system-ui;padding:24px;max-width:30em'>"
             b"<h2>grovy doesn't know the name &ldquo;{host}&rdquo;</h2><p>To protect against DNS rebinding, grovy only "
             b"answers to IP addresses and names it was told about. Either open it by IP address, or restart the "
             b"daemon with <code>GROVY_HOSTS={host}</code> in its environment.</p>")


HTTPS_PAGE = """<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>
<title>grovy</title><body style='font:16px system-ui;padding:24px;max-width:30em;line-height:1.45'>
<h2>grovy uses HTTPS now</h2>{cert}
<p><a href="{link}" style='font-size:1.15em'>Open grovy with HTTPS</a></p>"""

HTTPS_CERT = """<p>The first time on this device (and after each <code>grovy tls init</code>), install grovy's
certificate, so the browser trusts it. It is the file <code>grovy.crt</code> that <code>grovy tls init</code> made on the
computer: copy it to this device yourself (cable, AirDrop, a USB stick...). It is never downloaded from here, since
anyone on the network could swap it on its way.</p>"""


LOGIN_PAGE = (b"<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
              b"<title>grovy</title><body style='font:16px system-ui;padding:24px;max-width:30em'>"
              b"<h2>grovy: login needed</h2>{wrong}<p>Open the link printed by <code>grovy url</code> on the machine "
              b"(it ends in <code>?token=...</code>). Your browser remembers it for a year.</p>"
              # The home-screen app keeps cookies of its own (iPhone) and has no address bar to open the link in.
              b"<p>In grovy added to the home screen, paste the link here instead. Copy it with "
              b"&#8943; &rarr; Login link on a device that is logged in, or from <code>grovy url</code>.</p>"
              b"<form method=get action='/' style='display:flex;gap:8px;flex-wrap:wrap'>"
              b"<input name=token required autocomplete=off autocapitalize=off spellcheck=false "
              b"placeholder='Login link or token' aria-label='Login link or token' "
              b"style='flex:1 1 14em;font:inherit;padding:8px;border:1px solid #888;border-radius:8px'>"
              b"<button style='font:inherit;padding:8px 16px;border-radius:8px'>Log in</button></form>")
LOGIN_CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"


def _res(code, res, key=None):
    """(code, JSON body) for a Store answer: the result (under `key` if given) when it worked, else {"error": ...}."""
    if code != 200:
        return code, {"error": res}
    return code, ({key: res} if key else res)


class Http(http.server.BaseHTTPRequestHandler):
    server_version = "grovyd"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if core.env("DEBUG"):   # never the login token in the log (it comes in the URL)
            super().log_message(fmt, *(re.sub(r"token=[^&\s\"]*", "token=…", a) if isinstance(a, str) else a
                                       for a in args))

    def _send(self, code, body, ctype="application/json", extra=(), frame="DENY"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        textual = ctype.startswith("text/") or ctype.endswith(("json", "+xml", "javascript"))
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if textual else ""))
        self.send_header("Content-Length", str(len(body)))
        if not any(k == "Cache-Control" for k, _ in extra):
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", frame)
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in extra:
            self.send_header(k, v)
        # One request per connection: an idle keep-alive socket closed by our deadline at the moment the
        # browser reuses it makes that request fail ("page sometimes fails to load"). On a LAN a fresh
        # connection costs nothing.
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code, msg):
        self._send(code, {"error": msg})

    def _send_file(self, path, filename):
        """Stream a file from disk as a download: an attachment, octet-stream, never rendered on grovy's origin
        (nosniff + CSP none), so an arbitrary file a session offered can't run as a page here. No size limit: the
        bytes are streamed, not read into memory. Behind grovy's login, like every route past _authed()."""
        try:   # O_NONBLOCK: opening a fifo/device path would otherwise block here, before the S_ISREG check, with no
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)   # deadline on this handler. Regular-file reads ignore it.
        except OSError:
            return self._err(404, "not found")
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):   # not a directory, device, fifo, ...
                os.close(fd)
                fd = -1   # so a broken pipe while sending the 404 can't close this fd a second time
                return self._err(404, "not found")
            size = st.st_size
            self._download_headers(size, filename)
            left, f = size, os.fdopen(fd, "rb")   # f now owns fd
            fd = -1
            with f:
                while left > 0:
                    chunk = f.read(min(left, 1 << 16))
                    if not chunk:   # file shrank under us; Connection: close ends it cleanly
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except OSError:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _download_headers(self, size, filename, extra=()):
        """The headers of every download: an attachment, octet-stream, never rendered (nosniff + CSP none)."""
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{core.safe_filename(filename)}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'")
        for k, v in extra:
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()

    def _send_stream(self, sid, query):
        """GET /api/stream/ID?from=N: a stream's bytes from offset N to what it holds now, as a download. Its state
        and the offset to read from next are in X-Grovy-Stream-* headers. Bytes that change or go away while being
        sent end the connection short of Content-Length: the download fails rather than looking whole."""
        try:
            start = int(parse_qs(query).get("from", ["0"])[0])
        except ValueError:
            return self._send(400, registry.CmdError("invalid", "from: an offset").to_json())
        try:
            snap, n, chunks = self.server.store.objects.stream_chunks(sid, start)
        except registry.CmdError as e:
            return self._send(e.http_status, e.to_json())
        try:
            self._download_headers(n, snap["name"], [("X-Grovy-Stream-State", snap["state"]),
                                                     ("X-Grovy-Stream-Size", str(snap["size"])),
                                                     ("X-Grovy-Stream-Next", str(start + n))])
            for b in chunks:
                self.wfile.write(b)
        except (registry.CmdError, OSError):
            pass
        finally:
            chunks.close()

    def _watch_sse(self, query, caller=None):  # noqa: C901
        """GET /api/watch?cmd=NAME&args=JSON&min=SECONDS (a read command) or ?handle=ID (a cell, stream or promise):
        one `data:` event per "changed" ({"version", "result"|"value"|"error"}), the first at once; {"end": true}
        last. As the user (the login cookie got us here), or (`caller`: GET /api/peer/watch) the caller a hub
        forwards; &machine=pc follows it on another machine (grovylib/peercmds.py)."""
        qs = parse_qs(query)
        one = lambda k: (qs.get(k) or [None])[0]  # noqa: E731
        try:
            args = json.loads(one("args")) if one("args") else {}
            spec = json.loads(one("spec")) if one("spec") else None
            map_, filter_ = _fn_param(one("map")), _fn_param(one("filter"))
            min_interval = float(one("min") or 0)
        except (ValueError, RecursionError):
            return self._send(400, registry.CmdError("invalid", "args, spec: JSON objects; map, filter: twig; "
                                                                "min: seconds").to_json())
        store = self.server.store
        hub = caller is not None   # a hub's: counted apart from the browsers at its address (the tunnel's 127.0.0.1)
        try:
            sub = watches.subscribe(store, caller or registry.Caller.user(), one("cmd"), args, one("handle"),
                                    min_interval, client=("hub", self.client_address[0]) if hub else
                                    self.client_address[0], spec=spec, map=map_, filter=filter_,
                                    machine=None if hub else one("machine") or None)
        except registry.CmdError as e:
            return self._send(e.http_status, e.to_json())
        if hub:   # a hub's: its callers never end each other's; when the pool is full a new one is refused
            pool = [s for s in list(self.server.watchers) if getattr(s, "hub_key", None) is not None]
            room = HUB_WATCHES - (0 if sub_caller_is_user(caller) else HUB_USER_RESERVE)
            if len(pool) >= room:
                sub.close()
                return self._send(503, registry.CmdError("unavailable", "too many watches from other machines "
                                                                        "here: close some").to_json())
            # one forwarded caller's: a rule's count as its creator's (rule:ID@CREATOR), or rules would multiply it
            hub_id, _, rest = caller.principal.partition("/")
            sub.hub_key = f"{hub_id}/{rest.rpartition('@')[2]}" if "@" in rest else caller.principal
            mine = sorted((s for s in pool if s.hub_key == sub.hub_key), key=lambda s: s.opened)
            for old in mine[:max(0, len(mine) - (HUB_PER_CALLER - 1))]:
                old.close()
        else:
            mine = sorted((s for s in list(self.server.watchers) if s.client == sub.client
                           and getattr(s, "hub_key", None) is None), key=lambda s: s.opened)
            for old in mine[:max(0, len(mine) - (WATCH_PER_CLIENT - 1))]:
                old.close()
        self.server.watchers.add(sub)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            try:   # as for /api/events: a phone that went away without FIN
                self.connection.setsockopt(socket.IPPROTO_TCP, getattr(socket, "TCP_USER_TIMEOUT", 18), 30000)
            except OSError:
                pass
            while not self.server.stopping:
                m = sub.next(timeout=15)
                self.wfile.write(b": ping\n\n" if m is None else
                                 b"data: " + json.dumps(m, ensure_ascii=False).encode() + b"\n\n")
                self.wfile.flush()
                if m is not None and m.get("end"):
                    break
        except OSError:
            pass
        finally:
            sub.close()
            self.server.watchers.discard(sub)
            self.close_connection = True

    def _forwarded(self):
        """The caller a hub attests on /api/peer/... (X-Grovy-Principal; only a hub holds our token), or None."""
        try:
            return peercmds.caller_from_header(self.headers.get(peercmds.HEADER))
        except ValueError:
            return None

    @staticmethod
    def _bad_principal():
        return registry.CmdError("invalid", f"{peercmds.HEADER}: user, or HUB/PRINCIPAL").to_json()

    def _send_peer_stream(self, px, query):
        """GET /api/stream/ID of a hub handle standing for a peer's stream: its bytes, relayed from the peer's own
        /api/stream (the phone is the user there too), re-served with our download headers."""
        store = self.server.store
        try:
            peercmds.check_origin(store, px)
            start = int(parse_qs(query).get("from", ["0"])[0])
            if start < 0:
                raise ValueError
        except registry.CmdError as e:
            return self._send(e.http_status, e.to_json())
        except ValueError:
            return self._send(400, registry.CmdError("invalid", "from: an offset").to_json())
        p = store.peers.get(px.peer)
        if p is None:
            return self._send(404, registry.CmdError("not_found", f"no machine named {px.peer!r}").to_json())
        try:
            c, r = p.open("GET", f"/api/stream/{px.rid}?from={start}")
        except peers.PeerError as e:
            return self._send(503, registry.CmdError("unavailable", str(e)).to_json())
        try:
            if r.status != 200:
                try:
                    obj = json.loads(r.read(1 << 20))
                except (ValueError, OSError, http.client.HTTPException, RecursionError):
                    obj = {}
                e = peercmds._error(p, r.status, obj if isinstance(obj, dict) else {})
                return self._send(e.http_status, e.to_json())
            num = lambda k: str(int(r.getheader(k) or "0"))  # noqa: E731
            try:
                n = int(r.getheader("Content-Length") or "")
                extra = [("X-Grovy-Stream-State", re.sub(r"[^a-z]", "", r.getheader("X-Grovy-Stream-State") or "")[:16]),
                         ("X-Grovy-Stream-Size", num("X-Grovy-Stream-Size")),
                         ("X-Grovy-Stream-Next", num("X-Grovy-Stream-Next"))]
            except ValueError:
                return self._send(502, registry.CmdError("unavailable", f"{p.name} answered something unexpected").to_json())
            name = (re.search(r'filename="([^"]*)"', r.getheader("Content-Disposition") or "") or [None, "stream"])[1]
            self._download_headers(n, name or "stream", extra)
            left = n
            while left > 0:
                b = r.read(min(left, 1 << 16))
                if not b:
                    break
                self.wfile.write(b)
                left -= len(b)
        except (OSError, http.client.HTTPException):
            pass
        finally:
            c.close()

    def _authed(self):
        token = self.server.token
        if not token or not self.server.enforce:
            return True
        # Every credential offered is tried, not only the first: cookies ignore the port, so any page on this host
        # (another local server, a served folder) can set a junk grovy_token with a longer Path, which browsers send
        # first; taking only the first locked you out (cookie tossing). A junk value still never authenticates.
        offered = []
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            offered.append(auth[7:])
        for part in self.headers.get("Cookie", "").split(";")[:64]:
            k, _, v = part.strip().partition("=")
            if k in ("__Secure-grovy_token", "grovy_token", "ccs_token"):  # ccs_token: cookie set before the rename
                offered.append(v)
        ok = False
        for got in offered[:16]:
            ok = hmac.compare_digest(got.encode(), token.encode()) or ok   # (no early exit: constant work per value)
        return ok

    timeout = 30  # seconds of client silence before a connection is dropped
    HEADER_DEADLINE = 15  # whole request line + headers must arrive within this (per-recv timeouts can be trickled)
    tls = False         # this connection is HTTPS
    plain_on_tls = False   # plain HTTP to the HTTPS port: answered only with HTTPS_PAGE
    _raw = None         # with HTTPS: our own handle on the TCP socket, so _abort never touches the TLS object

    def setup(self):
        """With HTTPS, the handshake runs here, in this connection's thread (never in the accept loop, where one slow
        client would stall everyone), under the same deadline and idle eviction as a request's headers: the deadline
        covers both together."""
        ctx = self.server.ssl_ctx
        self.tls_failed = False
        self._since = time.monotonic()
        if not ctx:
            return super().setup()
        t = threading.Timer(self.HEADER_DEADLINE, self._abort)
        t.daemon = True
        try:
            self._raw = socket.socket(self.request.family, self.request.type, fileno=os.dup(self.request.fileno()))
            t.start()
            self.server.waiting_add(self)
            self.request.settimeout(self.timeout)
            if self.request.recv(1, socket.MSG_PEEK) == b"\x16":   # a TLS handshake record
                wrapped = ctx.wrap_socket(self.request, server_side=True, do_handshake_on_connect=False)
                self.request = wrapped   # only once wrapped: a failed wrap may already have detached the socket
                wrapped.do_handshake()
                self.tls = True
            else:
                self.plain_on_tls = True
            super().setup()
        except (OSError, ValueError, RuntimeError) as e:   # SSLError is an OSError: e.g. the phone doesn't trust us yet
            self.tls_failed = True   # no rfile/wfile: handle() and finish() skip their part
            if core.env("DEBUG"):
                print(f"grovyd: TLS handshake with {self.client_address[0]} failed: {e}", file=sys.stderr, flush=True)
        finally:
            t.cancel()
            self.server.waiting_remove(self)

    def handle(self):
        if self.tls_failed:
            return
        try:
            super().handle()
        except OSError:
            if not self.tls:
                raise
            # A TLS read on a socket the deadline shut down, or a browser's preconnect closed unused, raises where
            # plain HTTP reads b"" quietly. Nothing to report.

    def finish(self):
        try:
            if not self.tls_failed:
                super().finish()
        finally:
            if self._raw is not None:
                if isinstance(self.request, ssl.SSLSocket):   # wrapping detached the socket socketserver closes
                    try:
                        self.request.close()
                    except OSError:
                        pass
                self._raw.close()

    def handle_one_request(self):
        left = self.HEADER_DEADLINE - (time.monotonic() - self._since) if self._raw else self.HEADER_DEADLINE
        t = self._deadline = threading.Timer(max(left, 0.5), self._abort)
        t.daemon = True
        t.start()
        self.server.waiting_add(self)
        try:
            super().handle_one_request()
        finally:
            t.cancel()
            self.server.waiting_remove(self)

    def parse_request(self):
        ok = super().parse_request()  # reads the headers; past this point the deadline no longer applies
        self._deadline.cancel()
        self.server.waiting_remove(self)
        if ok and self.plain_on_tls:
            self._https_page()
            return False
        return ok

    def _https_page(self):
        """Plain http:// to the HTTPS port (an old link, or a phone that hasn't installed the certificate yet): point
        to https://. Never the certificate itself: over plain HTTP it could be swapped. Nothing private: the token is
        only echoed back to a request that already carried it."""
        self.close_connection = True
        if not self._host_ok():
            return self._err(403, "unknown Host header (add the name to GROVY_HOSTS)")
        url = urlsplit(self.path)
        if self.command != "GET":
            return self._err(400, "this grovy uses HTTPS")
        q = parse_qs(url.query).get("token", [""])[0]
        good = q and self.server.token and hmac.compare_digest(q.encode(), self.server.token.encode())
        link = "https://" + (self.headers.get("Host") or "").strip() + "/" + (f"?token={quote(q)}" if good else "")
        own = self.server.tls_paths == (tls.own_cert(), None)   # not with GROVY_TLS_CERT: nothing to install
        page = HTTPS_PAGE.replace("{cert}", HTTPS_CERT if own else "")
        self._send(200, page.replace("{link}", html_escape(link)).encode(), "text/html",
                   [("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")])

    def _abort(self):
        if core.env("DEBUG"):
            print(f"grovyd: closed idle connection from {self.client_address[0]} "
                  f"(no request within {self.HEADER_DEADLINE}s)", file=sys.stderr, flush=True)
        try:
            (self._raw or self.connection).shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _cookies(self, token):
        """Set-Cookie headers for a login. Over HTTPS the cookie is `__Secure-grovy_token` (Secure: never sent over
        plain HTTP), and the plain-HTTP one is deleted. A different name, so that if HTTPS is turned off again a login
        over http:// can still set `grovy_token` (a browser won't let http:// overwrite a Secure cookie of the same name)."""
        # SameSite=Lax, not Strict: Strict withholds the cookie on top-level navigations the browser treats as
        # cross-site, which includes a standalone PWA launched from the Android home screen, so every cold launch landed
        # on the login page. Lax still blocks CSRF here (actions are POST, guarded by the JSON/octet-stream content
        # type's forced preflight and the Origin check; GET API routes need the X-Grovy header a navigation can't set),
        # and only sends on top-level GETs.
        attrs = "Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000"
        if not self.tls:
            return [("Set-Cookie", f"grovy_token={token}; {attrs}")]
        return [("Set-Cookie", f"__Secure-grovy_token={token}; {attrs}; Secure"),
                ("Set-Cookie", "grovy_token=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")]

    def _host_ok(self):
        """DNS-rebinding guard: a browser reaching us through an attacker's name sends that name as
        Host. Accept only IP literals, localhost, this machine's names, and GROVY_HOSTS."""
        host = (self.headers.get("Host") or "").strip().lower()
        name = host[1:host.find("]")] if host.startswith("[") else host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        if "%" in name:   # an IPv6 zone id passes ip_address() with any text after it ("[::1%@evil.example#]")
            return False
        port = host[host.find("]") + 1:] if host.startswith("[") else host[len(name):] if host.count(":") == 1 else ""
        if port and not re.fullmatch(r":\d{1,5}", port):   # e.g. "127.0.0.1:x@evil.example", echoed in links
            return False
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return name in self.server.allowed_hosts

    def do_GET(self):
        if not self._host_ok():
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0][:100]
            if urlsplit(self.path).path == "/":
                return self._send(403, HOST_PAGE.replace(b"{host}", html_escape(host).encode()), "text/html")
            return self._err(403, "unknown Host header (add the name to GROVY_HOSTS)")
        url = urlsplit(self.path)
        path = url.path
        wrong = False
        if path == "/" and self.server.token:
            q = parse_qs(url.query).get("token", [""])[0].strip()
            if "token=" in q:   # the whole login link, pasted into the login page's field
                q = parse_qs(urlsplit(q).query).get("token", [""])[0].strip()
            if q and hmac.compare_digest(q.encode(), self.server.token.encode()):
                # Lax (see _cookies): a scanned QR or a messaged link opens this from outside the origin
                return self._send(303, b"", "text/plain", [
                    ("Location", "/"),
                    *self._cookies(q)])
            wrong = bool(q)
        if path.startswith("/assets/") and path[8:] in ASSETS:   # icons and backdrop: nothing private
            try:
                with open(os.path.join(ASSETS_DIR, path[8:]), "rb") as f:
                    data = f.read()
            except OSError:
                return self._err(404, "not found")
            ctype = ASSETS[path[8:]]
            return self._send(200, data, ctype, [("Cache-Control", "max-age=86400")] +
                              ([("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")]
                               if ctype == "image/svg+xml" else []))
        if path == "/manifest.webmanifest":
            return self._send(200, MANIFEST, "application/manifest+json")
        if path == "/sw.js":   # the service worker (sw.js): at the root, so it may cover the whole app. Nothing private
            try:
                with open(SW_PATH, "rb") as f:
                    sw = f.read()
            except OSError:
                return self._err(404, "not found")
            return self._send(200, sw, "text/javascript", [("Cache-Control", "no-cache"),
                              ("Content-Security-Policy", "default-src 'none'; connect-src 'self'; img-src 'self'")])
        m = re.fullmatch(r"/s/([0-9a-f]{32})", path)
        if m:   # a shared page: its link is the credential, and it grants nothing but this page
            got = self.server.store.shared_page_html(m.group(1))
            if not got:
                return self._send(404, b"Not found (this page is no longer shared).", "text/plain")
            return self._send(200, got[1], "text/html", [("Content-Security-Policy", pages.PAGE_CSP)])
        if self.server.store.peers:   # a peer's shared page (/s/pc:TOKEN): the link is the credential there too
            got = self.server.store.peers.shared(path)
            if got:
                return self._peer_reply(got)
        if not self._authed():
            if path == "/":
                return self._send(401, LOGIN_PAGE.replace(b"{wrong}", b"<p style='color:#c33'>That link or token "
                                  b"didn't work: copy it again.</p>" if wrong else b""), "text/html",
                                  [("Content-Security-Policy", LOGIN_CSP)])
            return self._err(401, "token required: open /?token=...")
        store = self.server.store
        if store.peers:   # a peer's session, id or file (pc:...): proxied to it (grovylib/peers.py)
            got = store.peers.handle_get(path, url.query, self.headers.get("X-Grovy") == "1")
            if got:
                return self._peer_reply(got)
        if path == "/":
            self.server.refresh_index()
            index, csp = self.server.page   # one read: a reload in between can't pair a page with another's CSP
            extra = [("Content-Security-Policy", csp)]
            if self.tls and self.server.token and re.search(r"(^|;)\s*grovy_token=", self.headers.get("Cookie", "")):
                # A phone logged in over plain HTTP holds a cookie without Secure, which it would keep sending in
                # the clear to the http:// address: swap it for the Secure one.
                extra += self._cookies(self.server.token)
            return self._send(200, index, "text/html", extra)
        if path == "/api/sessions":
            if store.peers:   # other machines' sessions too, and whether each is reachable
                with store.lock:   # another machine's session is pinned here, where it is shown (session.set)
                    pins = set(store.pins)
                merged = [dict(s, pinned=s.get("name") in pins) if ":" in str(s.get("name")) else s
                          for s in store.peers.merge_sessions(store.list_sessions())]
                return self._send(200, {"sessions": merged, "now": time.time(),
                                        "host": socket.gethostname().split(".")[0],
                                        "peers": store.peers.status()["peers"], **grants_problem()})
            return self._send(200, {"sessions": store.list_sessions(), "now": time.time(), **grants_problem()})
        if path == "/api/permissions":
            return self._send(200, {"permissions": store.permissions()})
        machine = parse_qs(url.query).get("machine", [""])[0] or None   # another machine's registry (peercmds.py)
        if path == "/api/cmd":   # every command and domain type, with their schemas (grovylib/registry.py)
            if machine:
                try:
                    return self._send(200, peercmds.describe(store, machine))
                except registry.CmdError as e:
                    return self._send(e.http_status, e.to_json())
            # forwarding: this grovyd takes commands a hub forwards (/api/peer/...): what a hub checks before
            # running commands here (grovylib/peercmds.py; a grovyd without it would run them as the user)
            return self._send(200, dict(store.registry.describe(), forwarding=1))
        if path == "/api/cmd-complete":   # candidates for a domain type's picker: ?type=grovy:session&prefix=
            qs = parse_qs(url.query)
            return self._send(200, {"result": complete(store, qs.get("type", [""])[0], qs.get("prefix", [""])[0],
                                                       registry.Caller.user(), machine)})
        m = re.fullmatch(r"/api/cmd/([a-z0-9_.-]{1,140})", path)
        if m:
            if machine:
                try:
                    return self._send(200, peercmds.describe(store, machine, m.group(1)))
                except registry.CmdError as e:
                    return self._send(e.http_status, e.to_json())
            d = store.registry.describe(m.group(1))
            return self._send(200, d) if d else self._send(404, registry.CmdError(
                "not_found", f"no command {m.group(1)!r}").to_json())
        if path == "/api/events":
            return self._sse()
        if path == "/api/watch":   # follow a watch (grovylib/objects.py)
            return self._watch_sse(url.query)
        if path == "/api/peer/complete":   # completion a hub forwards, as the caller it attests (peercmds.complete)
            fwd = self._forwarded()
            if fwd is None:
                return self._send(400, self._bad_principal())
            qs = parse_qs(url.query)
            t, prefix = qs.get("type", [""])[0], qs.get("prefix", [""])[0]
            ok = peercmds.may_complete(store, fwd, t)
            return self._send(200, {"result": store.registry.complete(store, t, prefix, fwd) if ok else []})
        if path == "/api/peer/watch":   # a watch a hub forwards, as the caller it attests (grovylib/peercmds.py)
            fwd = self._forwarded()
            if fwd is None:
                return self._send(400, self._bad_principal())
            return self._watch_sse(url.query, caller=fwd)
        m = re.fullmatch(r"/api/stream/([0-9a-f]{32})", path)
        if m:   # a stream's bytes from an offset: a download, never rendered
            px = peercmds.proxy(store, m.group(1))
            if px is not None:   # a hub handle standing for another machine's stream
                return self._send_peer_stream(px, url.query)
            return self._send_stream(m.group(1), url.query)
        if path == "/api/model":   # ⚙ → Model
            return self._send(200, claude.model_info())
        if path == "/api/projects":
            # each folder with a rough "last worked on" time, so the picker can offer a most-recent sort
            # ?main=1 (asked by a page whose Worktrees extension chooses a worktree after its repo): main checkouts only
            # (the same as project.list: grovylib/routecmds.py)
            only_main = parse_qs(url.query).get("main") == ["1"]
            return self._send(200, {"projects": routecmds.projects_listing(store, only_main)})
        if path == "/api/projects/new":   # where ⋯ → New project makes them
            return self._send(200, {"dir": newproject.projects_dir()})
        if path == "/api/update":   # is grovy up to date? (extensions/update.js) — from the daily cached check, no network
            return self._send(200, update.update_status())
        if path == "/api/issues/projects":
            return self._send(*_res(*store.issue_projects(), key="projects"))
        m = re.fullmatch(r"/api/issues/([^/]+)", path)
        if m and core.valid_name(m.group(1)):
            return self._send(*_res(*store.issue_status(m.group(1))))
        if path == "/api/conversations":
            code, res = store.conversations(parse_qs(url.query).get("path", [""])[0])
            return self._send(code, {"conversations": res} if code == 200 else {"error": res})
        m = re.fullmatch(r"/api/(attachments|images)/([^/]+)/([^/]+)", path)
        if m:   # thumbnails and image widgets; only images, never rendered as anything else
            got = store.read_attachment(m.group(2), m.group(3), images=m.group(1) == "images")
            if not got:
                return self._err(404, "not found")
            return self._send(200, got[1], got[0], [("Cache-Control", "private, max-age=604800"),
                                                    ("Content-Security-Policy", "default-src 'none'")])
        m = re.fullmatch(r"/xfile/([0-9a-f]{32})", path)
        if m:   # a file a plugin offered with grovy.download (file-sharing): served from disk as a download, never rendered
            entry = store.plugins.download_entry(m.group(1)) if store.plugins else None
            if not entry:
                return self._err(404, "not found")
            return self._send_file(entry["path"], entry["name"])
        m = re.fullmatch(r"/api/sessions/([^/]+)/screen", path)
        if m and core.valid_name(m.group(1)):   # `grovy logs pc:NAME` from the trunk: the pane's recent text
            if self.headers.get("X-Grovy") != "1":
                return self._err(403, "X-Grovy header missing")
            n = parse_qs(url.query).get("lines", ["200"])[0]
            try:
                text = tmuxctl.capture(m.group(1), min(int(n), 5000) if n.isdigit() else 200)
            except (ValueError, RuntimeError) as e:
                return self._err(404, str(e))
            return self._send(200, {"text": text})
        m = re.fullmatch(r"/api/sessions/([^/]+)/history", path)
        if m and core.valid_name(m.group(1)):
            qs = parse_qs(url.query)
            q = (qs.get("q", [""])[0] or "").strip()[:200]
            try:
                before = int(qs.get("before", ["0"])[0]) or None
            except ValueError:
                return self._err(400, "bad 'before'")
            if not q and before is None:
                return self._err(400, "need 'before' or 'q'")
            return self._send(200, {"events": store.history(m.group(1), before=before, q=q or None)})
        m = re.fullmatch(r"/p/([0-9a-f]{32})", path)
        if m:
            got = store.page_html(m.group(1))
            if not got:
                return self._send(404, b"This page was deleted.", "text/plain")
            p, html = got
            return self._send(200, pages.with_bridge(html), "text/html",
                              [("Content-Security-Policy", pages.PAGE_CSP)], frame="SAMEORIGIN")
        if path == "/api/pages":
            if store.peers:
                return self._send(200, {"pages": store.peers.merge_pages(store.list_pages())})
            return self._send(200, {"pages": store.list_pages()})
        m = PLUGIN_PATH.fullmatch(path)
        if m and store.plugins is None and plugins_on():
            return self._err(503, "plugins are still loading: try again in a moment")
        if m and store.plugins:
            if self.headers.get("X-Grovy") != "1":   # only fetch() can add it: a tapped link or a navigation can't
                return self._err(403, "plugin routes are for grovy.api() (X-Grovy header missing)")
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            return self._send(*store.plugins.handle("GET", m.group(1), m.group(2), query, None))
        m = re.fullmatch(r"/api/sessions/([^/]+)/pages", path)
        if m and core.valid_name(m.group(1)):
            return self._send(200, {"pages": store.list_pages(m.group(1))})
        m = re.fullmatch(r"/api/sessions/([^/]+)/commands", path)
        if m and core.valid_name(m.group(1)):
            s = store.sessions.get(m.group(1))
            return self._send(200, {"commands": commands.commands_for(s.get("cwd"))}) if s else self._err(404, "unknown session")
        m = re.fullmatch(r"/api/sessions/([^/]+)", path)
        if m and core.valid_name(m.group(1)):
            d = store.detail(m.group(1))
            return self._send(200, d) if d else self._err(404, "unknown session")
        self._err(404, "not found")

    def do_POST(self):
        if not self._host_ok():
            return self._err(403, "unknown Host header (add the name to GROVY_HOSTS)")
        if not self._authed():
            return self._err(401, "unauthorized")
        # CSRF: JSON content type forces a CORS preflight we never answer; Origin, when sent, must be us.
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != self.headers.get("Host"):
            return self._err(403, "cross-origin request rejected")
        m = re.fullmatch(r"/api/sessions/([^/]+)/attachments", urlsplit(self.path).path)
        if m:   # a raw file body, streamed to disk; octet-stream still forces a CORS preflight
            return self._upload(m.group(1), urlsplit(self.path).path)
        if urlsplit(self.path).path == "/api/report/screenshot":   # Report's picture of the page (extensions/report.js)
            return self._report_shot()
        if urlsplit(self.path).path == "/api/issues/attachments":   # a file for a New issue, before its session exists
            return self._upload_issue()
        m = re.fullmatch(r"/api/sessions/([^/]+)/terminal", urlsplit(self.path).path)
        if m:   # `grovy attach pc:NAME` from the trunk (grovylib/terminal.py)
            return self._terminal(m.group(1))
        if urlsplit(self.path).path == "/api/shell":   # `grovy shell pc` from the trunk
            return self._terminal(None)
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self._err(415, "Content-Type must be application/json")
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._err(400, "bad Content-Length")
        if n > MAX_BODY:
            return self._err(413, "body too large")
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, RecursionError):
            return self._err(400, "invalid JSON object")
        path = urlsplit(self.path).path
        # Idempotency: the page retries an action once if the network drops it, with the same request id.
        # A repeat returns the first outcome (waiting if that one is still running) instead of acting twice.
        rid = self.headers.get("X-Request-Id", "")
        if not REQ_ID_RE.fullmatch(rid):
            return self._send(*self._route_post(path, body))
        with self.server.done_lock:
            entry = self.server.done.get(rid)
            first = entry is None
            if first:
                entry = self.server.done[rid] = {"ev": threading.Event(), "res": None, "t": core.now()}
                for k in [k for k, v in self.server.done.items() if core.now() - v["t"] > 600]:
                    del self.server.done[k]
        if first:
            try:
                entry["res"] = self._route_post(path, body)
            except Exception:
                entry["res"] = (500, {"error": "internal error"})
                raise
            finally:
                entry["ev"].set()
        elif not entry["ev"].wait(60):
            return self._err(503, "the original request is still running")
        return self._send(*entry["res"])

    def _peer_reply(self, got):
        """Send what grovylib/peers.py made of a request for a peer (see Peers.handle_get)."""
        kind = got[0]
        if kind == "json":
            return self._send(got[1], got[2])
        if kind == "raw":
            return self._send(got[1], got[3], got[2], got[4])
        if kind == "page":   # a peer's page: sandboxed by this hub's own PAGE_CSP, whatever the peer sent
            return self._send(200, got[1], "text/html", [("Content-Security-Policy", pages.PAGE_CSP)], frame="SAMEORIGIN")
        if kind == "shared":
            return self._send(200, got[1], "text/html", [("Content-Security-Policy", pages.PAGE_CSP)])
        if kind == "stream":
            return self._relay_download(got[1], got[2])
        return self._err(500, "internal error")

    def _relay_download(self, conn, resp):
        """A file a peer offered (/xfile/pc:TOKEN), streamed through as a download with the same headers as
        _send_file: never rendered here, whatever type the peer claims."""
        try:
            m = re.search(r'filename="([^"]*)"', resp.getheader("Content-Disposition") or "")
            safe = core.safe_filename(m.group(1) if m else "")
            try:
                size = int(resp.getheader("Content-Length") or "")
            except ValueError:
                size = None
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            if size is not None and size >= 0:
                self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{safe}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (OSError, http.client.HTTPException):
            pass   # either side went away: Connection: close ends the download short, and the browser says so
        finally:
            conn.close()

    def _upload(self, name, path):
        self.close_connection = True   # an error leaves the body unread
        store = self.server.store
        if store.peers:
            try:
                target = store.peers.upload_target(path)
            except peers.Answer as a:
                return self._send(a.code, a.body)
            if target:
                if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/octet-stream":
                    return self._err(415, "Content-Type must be application/octet-stream")
                try:
                    n = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    return self._err(411, "Content-Length required")
                if n < 0:
                    return self._err(400, "bad Content-Length")
                return self._send(*target[0].upload(target[1], self.headers.get("X-Filename", ""), self.rfile.read, n))
        if not core.valid_name(name):
            return self._err(404, "no such session")
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/octet-stream":
            return self._err(415, "Content-Type must be application/octet-stream")
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._err(411, "Content-Length required")
        code, res = self.server.store.save_attachment(name, unquote(self.headers.get("X-Filename", "")),
                                                      self.rfile.read, n)
        return self._send(code, res if code == 200 else {"error": res})

    def _report_shot(self):
        self.close_connection = True   # an error leaves the body unread
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/octet-stream":
            return self._err(415, "Content-Type must be application/octet-stream")
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._err(411, "Content-Length required")
        code, res = self.server.store.save_report_shot(self.rfile.read, n)
        return self._send(code, res if code == 200 else {"error": res})

    def _upload_issue(self):
        """A New issue's attachment (no session yet): staged in the shared attachments folder, named by absolute
        path in the issue's first message. Hub only; no peer proxy (New issue works on the hub)."""
        self.close_connection = True   # an error leaves the body unread
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/octet-stream":
            return self._err(415, "Content-Type must be application/octet-stream")
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._err(411, "Content-Length required")
        code, res = self.server.store.save_issue_attachment(unquote(self.headers.get("X-Filename", "")),
                                                            self.rfile.read, n)
        return self._send(code, res if code == 200 else {"error": res})

    def _route_post(self, path, body):
        """Run one POST action; returns (status, JSON body). Never sends anything itself."""
        store = self.server.store
        if store.peers:   # an action on a peer's session or id (pc:...): proxied to it (grovylib/peers.py)
            rid = self.headers.get("X-Request-Id", "")
            got = store.peers.handle_post(path, body, rid if REQ_ID_RE.fullmatch(rid) else None)
            if got:
                return got
        wrap = lambda code, res: (code, {"status": res} if code == 200 else {"error": res})  # noqa: E731
        m = re.fullmatch(r"/api/cmd/([a-z0-9_.-]{1,140})", path)
        if m:   # a command, as the user (the login cookie got us here): {"result": ...} or {"error": {code, message}}
            machine = parse_qs(urlsplit(self.path).query).get("machine", [""])[0] or None
            try:
                return 200, {"result": store.registry.call(store, m.group(1), body, registry.Caller.user(),
                                                           machine=machine)}
            except registry.CmdError as e:
                return e.http_status, e.to_json()
        m = re.fullmatch(r"/api/peer/(cmd|resolve)/([a-z0-9_.-]{1,140})", path)
        if m:   # a command a hub forwards, as the caller it attests (grovylib/peercmds.py); resolve: what its
            fwd = self._forwarded()   # arguments name here, canonically, for the hub's grants (nothing runs)
            if fwd is None:
                return 400, self._bad_principal()
            try:
                if m.group(1) == "resolve":   # with what this machine decides for that caller (it never asks one)
                    info = {}
                    res = store.registry.resolve(store, m.group(2), body, fwd, info)
                    # and whether the defaults ask before it acts on another session's things (a hub without
                    # the command can't ask, so it refuses: peercmds.forward)
                    c = store.registry.get(m.group(2))
                    extra = {"other_session": c.other_session} if c is not None and c.other_session else {}
                    return 200, {"result": res, "decision": list(info["decision"]), "versions": info["versions"],
                                 **extra}
                return 200, {"result": store.registry.call(store, m.group(2), body, fwd)}
            except registry.CmdError as e:
                return e.http_status, e.to_json()
        m = re.fullmatch(r"/api/sessions/([^/]+)/prompts", path)
        if m and core.valid_name(m.group(1)):
            code, res = store.enqueue(m.group(1), body.get("text"), body.get("force") is True)
            return code, (res if code == 200 else {"error": res})
        m = re.fullmatch(r"/api/sessions/([^/]+)/side", path)   # a side question (grovy's /btw)
        if m and core.valid_name(m.group(1)):
            code, res = store.ask_side(m.group(1), body.get("question"))
            return code, (res if code == 200 else {"error": res})
        m = re.fullmatch(r"/api/permissions/([^/]+)/decision", path)
        if m and core.ID_RE.match(m.group(1)):
            return wrap(*store.decide(m.group(1), body.get("decision"), body.get("answers")))
        if path == "/api/client-error":  # the phone reports render errors it would otherwise swallow
            if core.now() - self.server.last_client_error > 5:
                self.server.last_client_error = core.now()
                msg = " | ".join(str(body.get(k, ""))[:2000].replace("\n", " ⏎ ") for k in ("view", "message", "stack"))
                print(f"grovyd: CLIENT ERROR from {self.client_address[0]}: {msg}", file=sys.stderr, flush=True)
            return 200, {"status": "logged"}
        if path == "/api/login-link":
            # For ⚙ → Login link (signing in another device). The cookie is HttpOnly so the page can't read it; only
            # a logged-in, same-origin POST (JSON, so a cross-site page can't even send it) gets the token back.
            return 200, {"token": self.server.token or ""}
        if path == "/api/sessions":
            return wrap(*store.create(body.get("name"), body.get("path"), body.get("ask"),
                                      body.get("resume"), body.get("fork"), body.get("model")))
        if path == "/api/model":   # ⚙ → Model: what new sessions start with
            try:
                return claude.set_default_model(body.get("model"))
            finally:
                store.objects.invalidate("model")   # (model.get's watchers)
        if path in ("/api/extensions", "/api/theme"):   # ⚙ → Extensions, ⚙ → Theme
            try:
                return appearance.set_extension(body.get("name"), body.get("on")) if path == "/api/extensions" \
                    else appearance.set_theme(body.get("theme"))
            finally:
                store.objects.invalidate("appearance")   # (theme.get's and extension.list's watchers)
        if path == "/api/update":   # "Check now" in the Settings sheet: ask GitHub right away, then report
            update.check_for_update(force=True)
            return 200, update.update_status()
        if path == "/api/projects/new":
            return _res(*store.new_project(body.get("kind"), body.get("name"), body.get("url")))
        if path == "/api/projects/start":
            return _res(*store.start_project(body.get("path"), body.get("token"), body.get("text") or "",
                                             body.get("ask"), body.get("trust")))
        if path == "/api/projects/discard":
            return _res(*store.discard_project(body.get("path"), body.get("token")), key="message")
        if path == "/api/issues":
            return _res(*store.create_issue(body.get("path"), body.get("text"), body.get("ask")))
        if path == "/api/restart":   # the command palette's "Restart grovy": the daemon, from the code on disk
            return restart_daemon(self.server)   # (and grovy.restart)
        if path == "/api/report":   # the "report" paint overlay (extensions/report.js): an issue in grovy's own repo
            return _res(*store.report_grovy_issue(body.get("note"), body.get("context"), body.get("ask")))
        m = re.fullmatch(r"/api/issues/([^/]+)/(finish|rebase|discard)", path)
        if m and core.valid_name(m.group(1)):
            if m.group(2) == "finish":
                return _res(*store.finish_issue(m.group(1), body.get("tip")))
            if m.group(2) == "rebase":
                return _res(*store.rebase_issue(m.group(1)))
            return _res(*store.discard_issue(m.group(1)))
        m = re.fullmatch(r"/api/sessions/([^/]+)/rename", path)
        if m and core.valid_name(m.group(1)):
            return wrap(*store.rename(m.group(1), body.get("name")))
        m = re.fullmatch(r"/api/sessions/([^/]+)/restart", path)
        if m and core.valid_name(m.group(1)):
            return wrap(*store.restart(m.group(1), force=body.get("force") is True))
        m = re.fullmatch(r"/api/sessions/([^/]+)/(resume|kill|forget|interrupt)", path)
        if m and core.valid_name(m.group(1)):
            return wrap(*getattr(store, m.group(2))(m.group(1)))
        m = re.fullmatch(r"/api/pages/([^/]+)/share", path)
        if m and core.ID_RE.match(m.group(1)):
            if not isinstance(body.get("shared"), bool):
                return 400, {"error": "shared: true or false"}
            code, res = store.share_page(m.group(1), body["shared"])
            return code, ({"page": res} if code == 200 else {"error": res})
        m = re.fullmatch(r"/api/pages/([^/]+)/delete", path)
        if m and core.ID_RE.match(m.group(1)):
            return wrap(*store.delete_page(m.group(1)))
        m = PLUGIN_PATH.fullmatch(path)
        if m and store.plugins is None and plugins_on():
            return 503, {"error": "plugins are still loading: try again in a moment"}
        if m and store.plugins:
            return store.plugins.handle("POST", m.group(1), m.group(2), {}, body)
        m = re.fullmatch(r"/api/prompts/([^/]+)/cancel", path)
        if m and core.ID_RE.match(m.group(1)):
            return wrap(*store.cancel_prompt(m.group(1)))
        return 404, {"error": "not found"}

    def _terminal(self, name):
        """A terminal on a session (name None: a login shell), for `grovy attach`/`grovy shell` from another machine:
        only with GROVY_TERMINAL=on, only from a client that sends the Upgrade header (a browser page can't), then
        relayed until either side ends it."""
        if not terminal.enabled():
            return self._err(403, "the terminal is off on this computer (its grovy setup, or GROVY_TERMINAL=on)")
        if self.headers.get("X-Grovy") != "1" or self.headers.get("Upgrade") != terminal.UPGRADE:
            return self._err(400, "not a terminal request")
        if name is not None and (not core.valid_name(name) or not tmuxctl.tmux_alive(name)):
            return self._err(404, f"no live session {name!r} here")
        what = "a shell" if name is None else name
        def num(h, d):
            v = self.headers.get(h, "")
            return int(v) if v.isascii() and v.isdigit() and 1 <= int(v) <= 1000 else d
        rows, cols, term = num("X-Rows", 24), num("X-Cols", 80), self.headers.get("X-Term", "")
        self.close_connection = True
        self.send_response(101)
        self.send_header("Upgrade", terminal.UPGRADE)
        self.send_header("Connection", "Upgrade")
        self.end_headers()
        self.wfile.flush()
        print(f"grovyd: terminal opened on {what}", file=sys.stderr, flush=True)
        try:
            terminal.serve(self.connection, name, rows, cols, term)
        except Exception as e:   # the stream is ours now: never a traceback into the handler
            print(f"grovyd: terminal on {what} ended: {e}", file=sys.stderr, flush=True)
        print(f"grovyd: terminal closed on {what}", file=sys.stderr, flush=True)

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        q = Subscriber(maxlen=100)
        q.client = self.client_address[0]
        if parse_qs(urlsplit(self.path).query).get("notify") == ["1"]:
            # A hub following this daemon (grovylib/peers.py): it also gets the notifications, and it is counted apart
            # from the browsers at the same address (through the SSH tunnel that's 127.0.0.1, like a local browser).
            q.notify, q.client = True, ("peer", q.client)
        store = self.server.store
        try:  # a phone that sleeps or changes network never sends FIN: abort once data goes unacknowledged 30s
            self.connection.setsockopt(socket.IPPROTO_TCP, getattr(socket, "TCP_USER_TIMEOUT", 18), 30000)
        except OSError:
            pass
        # Each wake-up opens a new stream while the old one may linger: keep only the newest few per client,
        # so stale streams can't pile up to the connection cap and block page loads.
        same = sorted((s for s in list(store.subscribers) if getattr(s, "client", None) == q.client),
                      key=lambda s: s.opened)
        for old in same[:max(0, len(same) - (SSE_PER_CLIENT - 1))]:
            old.kill = True
            old.wake.set()
        store.subscribers.add(q)
        try:
            self.wfile.write(b"retry: 3000\ndata: {\"hello\":1}\n\n")
            self.wfile.flush()
            while not self.server.stopping and not q.kill:
                q.wake.wait(15)
                q.wake.clear()
                if q.kill:
                    break
                out = b""
                while q:
                    out += b"data: " + q.popleft().encode() + b"\n\n"
                self.wfile.write(out or b": ping\n\n")
                self.wfile.flush()
        except OSError:
            pass
        finally:
            store.subscribers.discard(q)
            self.close_connection = True


class Subscriber(deque):
    """One SSE client: a bounded queue of messages plus a wake-up event."""

    def __init__(self, maxlen):
        super().__init__(maxlen=maxlen)
        self.wake = threading.Event()
        self.kill = False
        self.opened = time.monotonic()
        self.client = None

    __hash__ = object.__hash__  # identity semantics so subscribers can live in a set

    def __eq__(self, other):
        return self is other


def code_loads():
    """None if the code on disk imports (grovyd and all of grovylib), else why not: checked in a separate Python before
    a restart replaces this daemon with it, so a broken checkout can't take grovy down from the page."""
    try:
        r = subprocess.run([sys.executable, "-c", "import grovyd"], cwd=core.HERE, capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return f"couldn't check it: {e}"
    if r.returncode == 0:
        return None
    lines = (r.stderr or r.stdout or "").strip().splitlines()
    return lines[-1] if lines else f"exit {r.returncode}"


def grants_problem():
    """{"grants_error": why} while grants.json can't be read (everyone but the phone is refused: the list says so),
    else {}."""
    why = grants.problem()
    return {"grants_error": why} if why else {}


def start_env():
    """What a session grovyd starts gets from grovyd's own environment (claude's path, GROVY_WIDGETS, GROVY_HOME): the
    CLI compares its own before `grovy new/resume` go through session.new/resume (cli.check_start_env)."""
    return {"claude": shutil.which(claude.claude_cmd()), "widgets": core.env("WIDGETS"), "home": core.home_env(),
            # never taken from the caller (a PYTHONPATH chooses the code the new session's hooks run): only noted
            "pythonpath": os.environ.get("PYTHONPATH"), "permission_timeout": core.PERMISSION_TIMEOUT}


def pid_path():
    """$STATE/grovyd.pid while grovyd runs: the CLI acts on tmux directly only when no grovyd is running, however the
    socket's path was spelled (cli._command)."""
    return os.path.join(core.state_dir(), "grovyd.pid")


def stop_on_signals(httpd, sigs=(signal.SIGTERM,)):
    """SIGTERM (systemd, which waits for the process to exit before starting another) stops the daemon the way Ctrl-C
    does: serve_forever returns and serve()'s cleanup runs (asks refused, rules stopped, notifications flushed). The
    handler only starts a thread that asks serve_forever to return: it takes no lock, so a signal arriving while
    one is held can't deadlock. SIGHUP keeps its default (die at once): `tmux respawn-pane -k`, the documented
    restart, sends it and starts the new daemon without waiting, so an old one still answering on the socket or
    holding the port while it cleaned up would make the new one exit ("already running"), and the grovyd tmux
    session with it."""
    def stop(signum, frame):
        threading.Thread(target=httpd.shutdown, name="grovy-stop", daemon=True).start()
    for s in sigs:
        signal.signal(s, stop)


def restart_daemon(httpd):
    """Restart grovyd from the code on disk, if it loads: /api/restart and the command grovy.restart (user-only).
    Returns (status, JSON body)."""
    why = code_loads()
    if why:
        return 409, {"error": "not restarted: the code on disk doesn't load: " + why}
    restart_in_place(httpd)
    return 200, {"status": "restarting"}


def restart_in_place(httpd, delay=0.5, execv=os.execv):
    """Replace this daemon with a fresh one from the code on disk: the same process (so the same tmux pane or systemd
    unit, with the same arguments and environment). exec closes every socket (Python makes them non-inheritable), so
    the new daemon binds the port again and finds the hooks' socket file stale, which serve() clears. Closing them
    here instead would end serve_forever on the main thread, and the process would exit before the exec. Claude
    sessions live in tmux and never notice; events sent in the ~1s gap are lost, as with any restart. Runs on its own
    thread, after delay, so the answer to the request that asked for it gets out first."""
    def go():
        time.sleep(delay)
        httpd.stopping = True
        st = httpd.store
        try:
            st.flush_live()
        except Exception:
            pass
        print("grovyd: restarting (asked from the page)", file=sys.stderr, flush=True)
        try:
            with st.lock:   # never mid-change: nothing holds it across a write; a successful exec never comes back
                execv(sys.executable, getattr(sys, "orig_argv", None) or [sys.executable] + sys.argv)
        except OSError as e:   # still the old daemon, still serving
            httpd.stopping = False
            print(f"grovyd: restart failed: {e}", file=sys.stderr, flush=True)
    threading.Thread(target=go, name="grovy-restart", daemon=True).start()


class HttpServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    stopping = False
    enforce = True
    done_lock = threading.Lock()
    last_client_error = 0
    allowed_hosts = {"localhost"}
    MAX_CONNECTIONS = 64
    ssl_ctx = None      # HTTPS when set (grovylib/tls.py); replaced whole when the certificate files change
    tls_paths = None
    tls_stamp = None

    def reload_tls(self):
        """Load the certificate again if its files changed (`grovy tls init` again, a renewed Let's Encrypt
        certificate). A bad file keeps the previous certificate. Returns False if nothing could be loaded."""
        if not self.tls_paths:
            return True
        s = tls.stamp(*self.tls_paths)
        if s is None or s == self.tls_stamp:
            return self.ssl_ctx is not None
        self.tls_stamp = s   # set even on failure: a half-written file is retried when it changes again
        try:
            self.ssl_ctx = tls.context(*self.tls_paths)
        except (OSError, ValueError) as e:   # SSLError is an OSError
            print(f"grovyd: can't load the HTTPS certificate {self.tls_paths[0]}: {e}" +
                  ("; keeping the previous one" if self.ssl_ctx else ""), file=sys.stderr, flush=True)
        return self.ssl_ctx is not None

    WAITING_PER_IP = 8   # connections from one address that haven't sent a request yet

    def server_activate(self):
        super().server_activate()
        self.done = {}  # X-Request-Id -> outcome of an action (idempotent retries)
        self._slots = threading.BoundedSemaphore(self.MAX_CONNECTIONS)
        self.watchers = set()   # /api/watch subscriptions (capped per client)
        self._waiting = {}   # handler -> (since, client ip): connected, request not yet received
        self._wlock = threading.Lock()

    def waiting_add(self, handler):
        with self._wlock:
            ip = handler.client_address[0]
            mine = sorted((t, h) for h, (t, i) in self._waiting.items() if i == ip)
            self._waiting[handler] = (time.monotonic(), ip)
        for _, h in mine[:max(0, len(mine) + 1 - self.WAITING_PER_IP)]:
            h._abort()

    def waiting_remove(self, handler):
        with self._wlock:
            self._waiting.pop(handler, None)

    def _evict_idle(self):
        """At the cap, close the connection that has waited longest without sending a request. A real
        request arrives within milliseconds of connecting, so idle sockets held open by someone without
        the token can't lock the phone out (they used to fill all slots for HEADER_DEADLINE each)."""
        with self._wlock:
            idle = [(t, h) for h, (t, _) in self._waiting.items() if time.monotonic() - t > 0.5]
        if idle:
            min(idle, key=lambda x: x[0])[1]._abort()
            return True
        return False

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):  # connection cap: refuse instead of spawning threads
            if not (self._evict_idle() and self._slots.acquire(timeout=1.0)):
                self.shutdown_request(request)
                return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
    index_mtime = None
    page = (b"", "default-src 'none'")   # (index.html as served, its CSP), always replaced together

    @property
    def index(self):
        return self.page[0]

    @property
    def csp(self):
        return self.page[1]

    def refresh_index(self):
        """Pick up edits to index.html, extensions/, custom.css, custom.js and themes (the files, which exist, and
        the choice) without a daemon restart (CSP hashes included)."""
        try:
            c = os.stat(INDEX_PATH)
            m = [(c.st_mtime_ns, c.st_size, c.st_ino)]
        except OSError:
            return
        for path in ([custom_path(name) for name in appearance.CUSTOM] + builtin_extensions()
                     + [appearance.extensions_off_path(), appearance.theme_path()] + appearance.theme_files()
                     + widgets.files()):
            try:
                c = os.stat(path)   # the inode too: a save replaces the file, maybe within one mtime tick, same size
                m.append((path, c.st_mtime_ns, c.st_size, c.st_ino))
            except OSError:
                m.append(None)
        if m != self.index_mtime:
            self.page = load_index()
            st = getattr(self, "store", None)
            if st is not None and self.index_mtime is not None:   # themes, extensions, widget files: their read
                st.objects.invalidate("appearance", "widget")    # commands' watchers recompute
            self.index_mtime = m


def serve(bind, port):
    sdir = core.state_dir()
    os.environ.pop("GROVY_SOCK", None)   # started from inside a session: the daemon's own requests use the shared socket
    try:   # HTTPS only if there is a certificate; one that's there but broken stops the daemon rather than fall back
        tls_paths = tls.cert_paths()
    except ValueError as e:
        core.die(str(e))
    ctx, tls_stamp = None, None
    if tls_paths:
        tls_stamp = tls.stamp(*tls_paths)   # before loading: a change in between is picked up by the next reload
        try:
            ctx = tls.context(*tls_paths)
        except (OSError, ValueError) as e:   # SSLError is an OSError
            core.die(f"can't load the HTTPS certificate {tls_paths[0]}: {e} (fix it, or start with GROVY_TLS=off)")
    notifier = None
    if core.env("NOTIFY_CMD"):
        notifier = notify.Notifier(core.env("NOTIFY_CMD"), core.env("PUBLIC_URL"))
    st = Store(sdir, notifier=notifier, oom=oom.OomGuard() if oom.OomGuard.available() else None)

    sp = core.sock_path()
    if os.path.exists(sp):
        try:  # refuse to start twice
            client.sock_request({"type": "status"}, timeout=1)
            print(f"grovyd: already running (socket {sp})", file=sys.stderr)
            return 1
        except (OSError, ValueError):
            os.unlink(sp)
    old = os.umask(0o177)
    sock = SockServer(sp, SockHandler)
    os.umask(old)
    sock.store = st
    st.socks = SessionSocks(sock)   # opened from sessions.json by st.reconcile() below

    httpd = HttpServer((bind, port), Http)
    httpd.store = st
    httpd.tls_paths, httpd.tls_stamp, httpd.ssl_ctx = tls_paths, tls_stamp, ctx
    # A token is always required, loopback included: other local users and DNS-rebinding pages can
    # reach 127.0.0.1 too. Generated once into the state dir; see `grovy url`. GROVY_AUTH=off keeps it
    # optional, e.g. while enrolling a phone that can only read the link through this page.
    loopback = bind in ("127.0.0.1", "::1", "localhost")
    httpd.token = core.load_token(create=True)
    host = socket.gethostname().lower()
    httpd.allowed_hosts = {"localhost", host, host.split(".")[0] + ".local", socket.getfqdn().lower()} | {
        h.strip().lower() for h in core.env("HOSTS", "").split(",") if h.strip()}
    httpd.enforce = core.env("AUTH", "on") != "off"
    httpd.refresh_index()
    for e in widgets.load()["errors"]:   # reported, never fatal (also in widget.list and grovy help widget)
        print(f"grovyd: widget file {e['file']} not loaded: {e['error']}", file=sys.stderr)
    st.restart_daemon = lambda: restart_daemon(httpd)   # grovy.restart and login.get (grovylib/routecmds.py)
    st.login_token = lambda: httpd.token or ""
    url = f"{'https' if httpd.ssl_ctx else 'http'}://{bind}:{port}/"
    sock.url = url
    sock.tls_cert = tls_paths[0] if tls_paths else None

    stop_on_signals(httpd)   # (from here: one arriving before serve_forever ends it as soon as it starts)
    try:
        core.atomic_write_json(pid_path(), {"pid": os.getpid()})
    except OSError as e:
        print(f"grovyd: can't write {pid_path()}: {e}", file=sys.stderr)
    st.peers = peers.Peers(st)
    st.peers.reload()   # other machines' grovy, from ~/.config/grovy/peers.json (none: nothing changes)
    st.reconcile()
    threading.Thread(target=sock.serve_forever, daemon=True).start()

    def load_plugins():   # once the sockets are up (and this is the only daemon): plugins never delay hooks or the page
        try:
            st.plugins = plugins.Plugins(st, builtin=plugins.BUILTIN_DIR).load()
        except Exception as e:   # never leave st.plugins None: its routes would answer "still loading" for good
            print(f"grovyd: plugins failed to load: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            st.plugins = plugins.Plugins(st, folder="/nonexistent")
        try:   # the nouns the SessionStart hint names (claude.session_hint, read by the hooks from this file)
            claude.save_hint_nouns([n for n in st.registry.names()   # nouns Claude can use: not only user-only ones
                                    if not st.registry.get(n).user_only])
        except Exception as e:
            print(f"grovyd: hint nouns not saved: {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    threading.Thread(target=load_plugins, name="grovy-plugin-load", daemon=True).start()

    def start_rules():   # (after reconcile: a rule whose creating session is gone is disabled, not run)
        try:
            st.rules = rules.Rules(st)
            st.rules.start()
        except Exception as e:   # the daemon runs without rules rather than not at all
            print(f"grovyd: rules failed to start: {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    threading.Thread(target=start_rules, name="grovy-rules-start", daemon=True).start()

    def loop():
        while True:
            time.sleep(RECONCILE_EVERY)
            try:
                st.reconcile()
                st.flush_live()
                st.objects.sweep()   # streams, promises, cells past their TTL
            except Exception as e:  # keep the daemon alive; surface the problem
                print(f"grovyd: reconcile error: {e}", file=sys.stderr)
            try:
                st.peers.reload()
            except Exception as e:
                print(f"grovyd: peers reload error: {e}", file=sys.stderr)
            try:
                httpd.reload_tls()
            except Exception as e:
                print(f"grovyd: HTTPS certificate reload error: {e}", file=sys.stderr)
            try:   # edited theme, extension or widget files reach the page and watches even with no page loading
                httpd.refresh_index()
            except Exception as e:
                print(f"grovyd: page reload error: {e}", file=sys.stderr)
            try:
                update.check_for_update()   # ask GitHub for the newest tag, at most once a day (opt-out: GROVY_UPDATE_CHECK=off)
            except Exception as e:
                print(f"grovyd: update check error: {e}", file=sys.stderr)

    threading.Thread(target=loop, daemon=True).start()

    def tail():   # a turn's steps, from Claude's transcript (grovylib/steps.py); hooks also read it at each tool call
        while True:
            time.sleep(STEPS_EVERY)
            st.tail_steps()

    threading.Thread(target=tail, name="grovy-steps", daemon=True).start()
    if not loopback and not httpd.enforce:
        print("grovyd: WARNING: listening beyond loopback with GROVY_AUTH=off; anyone on the network can use grovy",
              file=sys.stderr)
    print(f"grovyd: serving {url} (hooks on {sp})", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.stopping = True
        if st.plugins is not None:   # what plugins started outside grovy (exec's processes) stops with it
            st.plugins.stop()
        st.refuse_asks()   # consent never survives a restart: whoever waits is told no
        if st.rules is not None:
            st.rules.stop()
        st.notifications.flush(2)
        st.socks.close_all()
        sock.server_close()
        unlink_own(sp, pid_path())
    return 0


def unlink_own(sp, pidfile):
    """Remove this daemon's socket and pid file as it stops (its socket server already closed), but only while they
    are still its own: a daemon slow to stop must never take away a new one's, which found the socket refusing,
    cleared it and bound its own at the same path (the inode can be the same number again: it is no proof)."""
    try:
        with open(pidfile) as f:
            if json.load(f).get("pid") == os.getpid():
                os.unlink(pidfile)
    except (OSError, ValueError, AttributeError):
        pass
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1)
    try:
        probe.connect(sp)
        return   # someone listens there: not ours any more (ours is closed)
    except FileNotFoundError:
        return
    except OSError:
        pass   # refused: the file is still our closed socket's
    finally:
        probe.close()
    try:
        os.unlink(sp)
    except OSError:
        pass
