"""grovy's built-in http plugin: serve a folder over HTTP on the machine it runs on, as a job you can leave and come
back to (docs/DESIGN.md, "HTTP servers"); and the HTTP client (http.get, http.request.send, http.download.*: in
plugins/_http_client.py, loaded by setup() below; docs/DESIGN.md, "The HTTP client"). Through the plugin Api only, like any plugin; another machine's are its own
grovyd's (`--machine pc`: the folder and the port there, forwarded by the hub like any command, its handles proxied).

Commands:
    http.server.new {root, bind="127.0.0.1", port=0, listing=false}   serve the folder `root` (static files: GET and
        HEAD) on bind:port (0: one the system picks). Answers at once, once the port is bound: {server, url, address,
        port, state (a watch of the record), requests (a stream: one JSON line per request), result (a promise,
        resolved with the final record when it stops), stop (a Callable)}. `bind` is yours alone (the phone): anyone
        else serves on 127.0.0.1 only, so exposing a folder beyond this machine is always your decision.
    http.server.get {server}     the record (watchable): state starting | serving | stopped | failed | interrupted,
        url, address, port, root, listing, served (requests answered), bytes (body bytes sent), last_error, error
    http.server.list {where?, sort_by?}   yours (all of them, for you)
    http.server.stop {server}    stop serving (open connections are cut); the record says stopped
    http.server.remove {server}  forget a stopped one

How a request is served (everything else is refused, never guessed):
- The URL is a capability: every path must start with /SECRET/ (32 random hex characters per server, in `url`;
  constant-time compare), else 404 before the grants or the disk are looked at. A loopback port is open to every
  account on the machine: the secret, not loopback, is what keeps others out. A Host header that isn't an IP
  literal, localhost, or names another port is 400 (DNS rebinding).
- GET and HEAD only (others: 405); one request per connection (HTTP/1.0 style, `Connection: close`); no Range
  (the whole file, `Accept-Ranges: none`); no request body is read.
- The path is percent-decoded once to bytes; a backslash, a NUL or another control byte, a `.` or `..` part, or a
  part starting with `.` (dotfiles: ~/.ssh, ~/.config, .git...) is refused (400, or 404 for a dotfile). Query and
  fragment are ignored.
- It is opened from the root's descriptor (opened once, at start, and checked to be the canonical root), one part at
  a time with O_NOFOLLOW: **a symlink is never followed** (403), wherever it points, so nothing outside the root is
  ever reached, whatever changes on disk meanwhile. Only folders and regular files are served (a fifo, a device: 403).
- grovy's own folders (its state and config folders: the token, grants, keys) are never served, even under the root:
  each folder on the way is compared with them by device and inode (404); a root inside one is refused (for anyone
  but the user, one holding them too: the dispatcher, grovylib/protect.py).
- The root is a tree: a deny or ask rule on anything inside it refuses serving it (Api.authorize, grovy:tree), at
  start and at every re-check below.
- A folder: `/name` redirects to `/name/`; then its index.html if there is one, else a listing if listing=true
  (HTML, every name escaped; no dotfiles, no links), else 404.
- Content-Type from the name (mimetypes; else application/octet-stream), `X-Content-Type-Options: nosniff`,
  Content-Length from the open file (a file that grows meanwhile is sent as it was; one that shrinks ends short).
- Limits: OWNER_MAX servers per owner other than you, SERVERS_MAX for all of them (yours are never counted);
  CONN_MAX connections at once (more: 503 at once), a request line of LINE_MAX bytes, the stdlib's 100
  headers of 64 KB, HEAD_TIME s to send the request head, IO_TIME s for any one read or write after that
  (files are sent CHUNK bytes at a time: a reader slower than CHUNK per IO_TIME is cut).
- Authority is re-checked: before each request and every GRANT_EVERY s, the caller who started it must still be
  allowed http.server.new on the root and its tree (grovy.authorized, grovy.authorize); when that no longer holds, the server stops (failed:
  "no longer allowed"), as its handles stop working.
A daemon restart ends every server (its record says interrupted; never restarted on its own).
"""
import errno
import hmac
import html
import ipaddress
import mimetypes
import os
import secrets
import socket
import socketserver
import stat
import threading
import time
import urllib.parse
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, HTTPServer

SERVERS_MAX = 16      # servers running at once for owners other than you, all together (yours aren't counted)
OWNER_MAX = 4         # servers one owner other than you may run at once
CONN_MAX = 32         # connections one server handles at once (more: 503)
LINE_MAX = 8192       # bytes of the request line (more: 414)
HEAD_TIME = 10.0      # seconds a client has to send its request line and headers
IO_TIME = 30.0        # seconds any one read or write may wait once the request is in
TICK = 0.25           # seconds between two looks at stop / unload while no connection comes
GRANT_EVERY = 2.0     # seconds between two re-checks of the caller's authority while no request comes
CHUNK = 16 * 1024     # bytes read and sent at a time (IO_TIME applies to each: a reader slower than CHUNK per IO_TIME
                      # is cut)
LIST_MAX = 5000       # entries a listing shows (more: it says how many are left out)
PATH_SHOWN = 1000     # characters of a request's path in the log
START_WAIT = 10.0     # seconds a server job waits for its bound socket (handed over by new())

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
LOOPBACK = ("127.0.0.1", "::1")

KNOWN_INT = {"type": ["integer", "object"]}
STATE = {"enum": ["starting", "serving", "stopped", "failed", "interrupted"]}
HANDLE = {"type": ["object", "null"]}
CALLABLE = {"type": "object", "required": ["cmd", "args"], "properties": {"cmd": {"type": "string"},
                                                                         "args": {"type": "object"}}}
RECORD = {"type": "object", "required": ["server", "state", "root", "bind", "port", "url", "listing", "served",
                                         "bytes"], "properties": {
    "server": {"type": "string"}, "state": STATE, "who": {"type": ["string", "null"]},
    "created": {"type": ["number", "null"], "format": "time"},
    "started": {"type": ["number", "null"], "format": "time"},
    "ended": {"type": ["number", "null"], "format": "time"},
    "root": {"type": "string"}, "bind": {"type": "string"}, "address": {"type": "string"},
    "port": {"type": "integer"}, "url": {"type": "string"}, "listing": {"type": "boolean"},
    "served": {"type": "integer", "description": "requests answered (any status)"},
    "bytes": {"type": "integer", "description": "body bytes sent", "format": "bytes"},
    "connections": {"type": "integer", "description": "open now"},
    "last_request": {"type": ["number", "null"], "format": "time"},
    "last_error": {"type": ["string", "null"], "description": "the last request that failed on this side (5xx), why"},
    "error": {"type": ["object", "null"]}, "requests": HANDLE, "result": HANDLE, "watch": CALLABLE, "stop": CALLABLE,
    "log_full": {"type": "string"}}}

# the job helper's states, as a server shows them (running: starting until the port is served)
SHOWN = {"queued": "starting", "done": "stopped", "cancelled": "stopped", "failed": "failed",
         "interrupted": "interrupted"}

_lock = threading.Lock()
_slots = {}             # owner other than you -> servers bound now (reserved by new() before binding)
_handover = {}          # job id -> (Server, call): the bound socket new() hands to the job's thread
_handover_cv = threading.Condition(_lock)


def present(view, j):
    out = dict(view)
    st = j["state"]
    out["state"] = ("serving" if (j.get("progress") or {}).get("phase") == "serving" else "starting") \
        if st == "running" else SHOWN.get(st, st)
    out.pop("phase", None)
    out["requests"] = out.pop("log", None)
    out["stop"] = out.pop("cancel")
    out.setdefault("address", out.get("bind"))
    return out


def unknown(reason):
    return {"$unknown": {"reason": reason}}


def _opened_as(fd, path):
    """Is open descriptor `fd` the canonical `path` itself (no symlink swapped in since it was resolved)?"""
    try:
        if os.path.exists("/proc/self/fd"):
            return os.readlink(f"/proc/self/fd/{fd}") == path
        st, ft = os.stat(path), os.fstat(fd)
        return (st.st_dev, st.st_ino) == (ft.st_dev, ft.st_ino) and os.path.realpath(path) == path
    except OSError:
        return False


def own_folders(grovy):
    """(device, inode) of grovy's own folders (grovy.own_folders(): its settings, its state, its sockets' folder):
    never served, wherever they appear, whoever started the server."""
    return set(grovy.own_folders())


class Refused(Exception):
    def __init__(self, status, why):
        super().__init__(why)
        self.status, self.why = status, why


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True   # (TIME_WAIT only: Linux never lets two listeners share a port this way)
    request_queue_size = 64

    def __init__(self, address, family, rootfd, root, listing, forbidden, secret, owner):
        self.address_family = family
        HTTPServer.__init__(self, address, Handler, bind_and_activate=False)
        self.rootfd, self.root, self.listing, self.forbidden = rootfd, root, listing, forbidden
        self.secret, self.owner = secret.encode(), owner   # the capability: every URL starts /SECRET/
        self.ctx = None          # the job's ctx, once it runs
        self.allowed = lambda: True
        self.revoked = False     # a request found the caller's authority gone: the job stops
        self.mu = threading.Lock()
        self.conns = set()       # sockets being served now
        self.users = 0           # handlers using rootfd now (closed when the last one leaves after close())
        self.closing = False
        self.served = self.sent = 0
        self.last_error = None
        self.last_request = None
        self.timeout = TICK

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        socketserver.TCPServer.server_bind(self)   # (not HTTPServer's: its getfqdn is a DNS lookup)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        with self.mu:
            busy = self.closing or len(self.conns) >= CONN_MAX
            if not busy:
                self.conns.add(request)
                self.users += 1
        if busy:
            try:
                request.settimeout(1)
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            self.note(None, client_address, "-", "-", 503, 0)
            return
        try:
            self.show()
            socketserver.ThreadingMixIn.process_request(self, request, client_address)
        except BaseException:
            self._leave(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            socketserver.ThreadingMixIn.process_request_thread(self, request, client_address)
        finally:
            self._leave(request)

    def _leave(self, request):
        with self.mu:
            self.conns.discard(request)
            self.users -= 1
            last = self.closing and self.users == 0
        if last:
            self._close_root()
        self.show()

    def _close_root(self):
        with self.mu:
            fd, self.rootfd = self.rootfd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def close(self):
        """Stop: no new connection, open ones cut, the root's descriptor closed once nothing uses it."""
        with self.mu:
            self.closing = True
            conns = list(self.conns)
            idle = self.users == 0
        try:
            self.server_close()
        except OSError:
            pass
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if idle:
            self._close_root()

    def note(self, handler, remote, method, path, status, sent, error=None):
        """One request answered: counted, and a line in the request log."""
        with self.mu:
            self.served += 1
            self.sent += sent
            self.last_request = time.time()
            if error is not None:
                self.last_error = error[:500]
        ctx = self.ctx
        if ctx is not None:
            ctx.log({"time": round(self.last_request, 3), "method": method, "path": path, "status": status,
                     "bytes": sent, "remote": remote[0] if isinstance(remote, tuple) else str(remote)})
        self.show()

    def show(self):
        """The counts into the record. Never raises: a failed save must not leak a connection slot."""
        ctx = self.ctx
        if ctx is not None:
            with self.mu:
                f = {"served": self.served, "bytes": self.sent, "connections": len(self.conns),
                     "last_request": self.last_request, "last_error": self.last_error}
            try:
                ctx.progress(**f)
            except Exception:
                pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "grovy"
    sys_version = ""
    timeout = IO_TIME

    def setup(self):
        BaseHTTPRequestHandler.setup(self)
        self.status, self.sent, self.error, self.started, self.shown = None, 0, None, False, None
        self.connection.settimeout(min(HEAD_TIME, IO_TIME))
        self.head_by = time.monotonic() + HEAD_TIME
        # a client trickling its head byte by byte: cut at HEAD_TIME whatever each read waits
        self.timer = threading.Timer(HEAD_TIME, self._too_slow)
        self.timer.daemon = True
        self.timer.start()

    def _too_slow(self):
        if not self.started:
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle(self):
        try:
            self.handle_one_request()
        except (OSError, ValueError):
            pass
        finally:
            self.timer.cancel()
            if self.status is not None:
                path = getattr(self, "shown", None) or getattr(self, "path", "") or ""
                self.server.note(self, self.client_address, getattr(self, "command", None) or "-",
                                 path[:PATH_SHOWN], self.status, self.sent, self.error)
        self.close_connection = True

    def parse_request(self):
        if len(self.raw_requestline) > LINE_MAX:
            self.requestline, self.command, self.path = "", "-", ""
            self.request_version = "HTTP/1.0"
            self.send_error(414)
            return False
        ok = BaseHTTPRequestHandler.parse_request(self)
        if ok:
            self.started = True
            self.timer.cancel()
            self.connection.settimeout(IO_TIME)
        return ok

    # quiet: the request log is the job's stream
    def log_message(self, *a):
        pass

    def log_request(self, code="-", size="-"):
        try:
            self.status = int(getattr(code, "value", code))
        except (TypeError, ValueError):
            self.status = None

    def send_error(self, code, message=None, explain=None):
        self.status = code
        body = f"{code} {message or self.responses.get(code, ('',))[0]}\n".encode()
        try:
            self.send_response_only(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            if code == 405:
                self.send_header("Allow", "GET, HEAD")
            self.end_headers()
            if getattr(self, "command", None) != "HEAD":
                self.wfile.write(body)
                self.sent += len(body)
        except OSError:
            pass

    def _not_allowed(self):
        self.send_error(405)

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = _not_allowed

    def do_HEAD(self):
        self.do_GET(body=False)

    def do_GET(self, body=True):
        srv = self.server
        try:
            rest = self.gate()   # (nothing below runs, nothing on disk is touched, without the capability)
            if rest is None:
                return
            if not srv.allowed():
                self.error = "no longer allowed"
                return self.send_error(403, "no longer allowed")
            parts, is_dir_url = self.parts(rest)
            self.serve(parts, is_dir_url, body)
        except Refused as e:
            self.send_error(e.status, e.why)
        except OSError as e:
            if self.status is None:   # (before anything was sent: else the client sees the connection end short)
                self.error = f"{self.path[:200]}: {e.strerror or e}"
                self.send_error(500)

    def gate(self):
        """The Host header and the capability. Returns the path after /SECRET (starting with /), or None when a
        redirect was sent; raises Refused. A Host that isn't an IP literal, localhost or the bound address (a name
        an attacker's DNS points here: rebinding) is refused; so is a path not starting with the server's secret."""
        srv = self.server
        host = self.headers.get("Host")
        if host is not None:
            h, port = host.strip(), None
            if h.startswith("["):
                name, _, tail = h[1:].partition("]")
                if tail.startswith(":"):
                    port = tail[1:]
                elif tail:
                    raise Refused(400, "unknown Host")
            else:
                name, sep, port = h.rpartition(":") if h.count(":") == 1 else (h, "", None)
                if not sep:
                    name, port = h, None
            ok = name.lower() == "localhost"
            try:
                ipaddress.ip_address(name)
                ok = True
            except ValueError:
                pass
            if not ok or (port is not None and port != str(srv.server_port)):
                raise Refused(400, "unknown Host (use the server's URL)")
        raw = self.path
        if not raw.startswith("/"):
            raise Refused(400, "the path must start with /")   # (absolute-form and * are not served)
        raw = raw.split("#", 1)[0].split("?", 1)[0]
        seg, sep, rest = raw[1:].partition("/")
        if not hmac.compare_digest(seg.encode("latin-1", "replace"), srv.secret):
            self.shown = "(without the server's secret)"
            raise Refused(404, "not found")
        self.shown = "/" + rest
        if not sep:
            self.redirect("/" + seg + "/")
            return None
        return "/" + rest

    def parts(self, raw):
        """The path (after the secret) as name parts (bytes), or Refused. Whether it ended with / (a folder's
        URL)."""
        if "\\" in raw:
            raise Refused(400, "a backslash isn't served")
        b = urllib.parse.unquote_to_bytes(raw)
        if any(c < 0x20 or c == 0x7f for c in b) or b"\\" in b:
            raise Refused(400, "a control byte or a backslash isn't served")
        out = []
        for p in b.split(b"/"):
            if not p:
                continue
            if p in (b".", b".."):
                raise Refused(400, ". and .. aren't served")
            if p.startswith(b"."):
                raise Refused(404, "names starting with . aren't served")
            out.append(p)
        return out, b.endswith(b"/")

    def _check_dir(self, fd):
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) in self.server.forbidden:
            raise Refused(404, "not served")

    def serve(self, parts, is_dir_url, body):
        srv = self.server
        with srv.mu:
            root = srv.rootfd
            if root is None:
                raise Refused(503, "stopping")
            # its own descriptor of the root (ours to close; never a dup: a dup shares the directory offset with every
            # other request's, so two listings at once would each get part of the entries)
            fd = os.open(".", DIR_FLAGS, dir_fd=root)
        try:
            for p in parts[:-1]:
                try:
                    nfd = os.open(p, DIR_FLAGS, dir_fd=fd)
                except OSError as e:
                    raise self._refused(e, fd, p)
                os.close(fd)
                fd = nfd
                self._check_dir(fd)
            if parts:
                last = parts[-1]
                try:
                    nfd = os.open(last, FILE_FLAGS, dir_fd=fd)
                except OSError as e:
                    raise self._refused(e, fd, last)
                os.close(fd)
                fd = nfd
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode):
                self._check_dir(fd)
                if not is_dir_url:   # (built from the parts: never "//host", which a browser takes for a host)
                    return self.redirect("/" + srv.secret.decode() + "/" +
                                         "".join(urllib.parse.quote(p) + "/" for p in parts))
                return self.folder(fd, body)
            if not stat.S_ISREG(st.st_mode):
                raise Refused(403, "only files and folders are served")
            os.set_blocking(fd, True)
            name = parts[-1].decode("utf-8", "surrogateescape")
            return self.file(fd, st, name, body)
        finally:
            os.close(fd)

    @staticmethod
    def _refused(e, dfd, name):
        """An OSError opening `name` (in folder dfd) as a Refused (or itself: a 500)."""
        link = e.errno == errno.ELOOP
        if e.errno == errno.ENOTDIR:   # (O_DIRECTORY|O_NOFOLLOW on a link says ENOTDIR on Linux: which is it?)
            try:
                link = stat.S_ISLNK(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode)
            except OSError:
                pass
        if link:
            return Refused(403, "symlinks aren't followed")
        if e.errno in (errno.ENOENT, errno.ENOTDIR):
            return Refused(404, "not found")
        if e.errno == errno.EACCES:
            return Refused(403, "the system refused it")
        if e.errno in (errno.ENAMETOOLONG,):
            return Refused(414, "name too long")
        return e

    def headers_for(self, status, ctype, length, mtime=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Accept-Ranges", "none")
        if mtime is not None:
            self.send_header("Last-Modified", formatdate(mtime, usegmt=True))
        self.end_headers()

    def redirect(self, to):
        self.status = 301
        self.send_response(301)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def file(self, fd, st, name, body):
        ctype = mimetypes.guess_type(name, strict=False)[0] or "application/octet-stream"
        size = st.st_size
        self.headers_for(200, ctype, size, st.st_mtime)
        if not body:
            return
        left = size
        while left > 0:
            b = os.read(fd, min(CHUNK, left))
            if not b:
                break   # it shrank: the client sees fewer bytes than Content-Length (never another file's)
            self.wfile.write(b)
            self.sent += len(b)
            left -= len(b)

    def folder(self, fd, body):
        try:
            ifd = os.open("index.html", FILE_FLAGS, dir_fd=fd)
        except OSError:
            ifd = None
        if ifd is not None:
            try:
                st = os.fstat(ifd)
                if stat.S_ISREG(st.st_mode):
                    os.set_blocking(ifd, True)
                    return self.file(ifd, st, "index.html", body)
            finally:
                os.close(ifd)
        if not self.server.listing:
            raise Refused(404, "no index.html (and listing is off)")
        # names first (no stat): only what could be fetched (no dotfile, no control character or backslash, which a
        # request refuses), sorted; then stat in that order only until LIST_MAX are shown
        with os.scandir(fd) as it:
            names = sorted(e.name for e in it if not e.name.startswith(".") and "\\" not in e.name
                           and not any(ord(c) < 0x20 or ord(c) == 0x7f for c in e.name))
        entries, i = [], 0
        while i < len(names) and len(entries) < LIST_MAX:
            n = names[i]
            i += 1
            try:
                s = os.stat(n, dir_fd=fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(s.st_mode):
                if (s.st_dev, s.st_ino) not in self.server.forbidden:
                    entries.append((n, True))
            elif stat.S_ISREG(s.st_mode):
                entries.append((n, False))
        more = len(names) - i
        title = html.escape(urllib.parse.unquote(self.shown, errors="backslashreplace"))
        rows = []
        for n, d in entries:
            href = urllib.parse.quote(n.encode("utf-8", "surrogateescape")) + ("/" if d else "")
            text = html.escape(n.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")) + \
                ("/" if d else "")
            rows.append(f'<li><a href="{html.escape(href)}">{text}</a></li>')
        if more:
            rows.append(f"<li>({more} more names not shown)</li>")
        page = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                f"<title>{title}</title><h1>{title}</h1><ul>" + "".join(rows) + "</ul>").encode("utf-8")
        self.headers_for(200, "text/html; charset=utf-8", len(page))
        if body:
            self.wfile.write(page)
            self.sent += len(page)


def _family(bind):
    try:
        ip = ipaddress.ip_address(bind)
    except ValueError:
        return None
    return socket.AF_INET6 if ip.version == 6 else socket.AF_INET


def _url(bind, port, secret):
    ip = ipaddress.ip_address(bind)
    host = ("127.0.0.1" if ip.version == 4 else "::1") if ip.is_unspecified else bind
    return (f"http://[{host}]:{port}/" if ":" in host else f"http://{host}:{port}/") + secret + "/"


def _reserve(owner):
    """A server slot for `owner` (yours aren't counted), or grovy.Error unavailable."""
    if owner == "user":
        return
    with _lock:
        if _slots.get(owner, 0) >= OWNER_MAX:
            raise CapError(f"you have {OWNER_MAX} servers running already: stop one first")
        if sum(_slots.values()) >= SERVERS_MAX:
            raise CapError(f"{SERVERS_MAX} servers of sessions and scripts are running already: stop one first")
        _slots[owner] = _slots.get(owner, 0) + 1


def _release(owner):
    if owner == "user":
        return
    with _lock:
        n = _slots.get(owner, 0) - 1
        if n > 0:
            _slots[owner] = n
        else:
            _slots.pop(owner, None)


class CapError(Exception):
    pass


def search_hits(result, q):
    """search.find's HTTP servers (docs/DESIGN.md, "Search"): every word in its id, url, folder or state."""
    out = []
    for s in result:
        score = q.match("http server " + str(s.get("url")), s["server"], s.get("root"), s.get("state"))
        if score:
            out.append({"kind": "http-server", "title": s.get("url") or s["server"], "score": score,
                        "id": "http-server:" + s["server"], "snippet": f"{s.get('root')} · {s.get('state')}",
                        "data": {"server": s["server"], "url": s.get("url"), "state": s.get("state")},
                        "actions": [{"label": "details", "cmd": "http.server.get", "args": {"server": s["server"]}},
                                    {"label": "stop", "cmd": "http.server.stop", "args": {"server": s["server"]}}]})
    return out


SEARCH = {"kinds": ["http-server"], "args": lambda q: {}, "hits": search_hits, "budget": 3}


def setup(grovy):
    def run(ctx):
        with _handover_cv:
            end = time.monotonic() + START_WAIT
            while ctx.id not in _handover and time.monotonic() < end:
                _handover_cv.wait(end - time.monotonic())
            got = _handover.pop(ctx.id, None)
        if got is None:
            raise ctx.Failed("its socket was never handed over")
        srv, call = got
        try:
            srv.ctx = ctx

            def allowed():
                try:
                    ok = still(call)
                except RuntimeError:   # unloaded: grovyd is going
                    ok = False
                if not ok:
                    srv.revoked = True
                return ok
            srv.allowed = allowed
            ctx.progress(phase="serving")
            checked = time.monotonic()
            while not ctx.cancelled():
                if time.monotonic() - checked >= GRANT_EVERY:
                    checked = time.monotonic()
                    if not still(call):
                        raise ctx.Failed(f"no longer allowed: the grant to serve {ctx.args['root']} was revoked")
                if srv.revoked:
                    raise ctx.Failed(f"no longer allowed: the grant to serve {ctx.args['root']} was revoked")
                srv.handle_request()   # (one connection accepted, or TICK s without any)
            return None
        finally:
            srv.close()
            srv.show()
            _release(srv.owner)

    def tree(call):
        """What the grants say about everything below the root (a deny or ask on a folder inside it can't be bypassed
        by serving the folder above it; grovy's own folders: never, but for you): (decision, why)."""
        return grovy.authorize(call, [("grovy:tree", call.args["root"])])

    def still(call):
        """The caller may still serve the root: http.server.new on it, and on everything below it."""
        return grovy.authorized(call) and tree(call)[0] == "allow"

    def unclaimed(sid):
        """A socket no job took (it was stopped before it ran): closed, its slot given back."""
        with _lock:
            got = _handover.pop(sid, None)
        if got is not None:
            got[0].close()
            _release(got[0].owner)

    jobs = grovy.jobs("server", run, running=10 ** 6, prefix="http.server", cancel_verb="stop", present=present)
    JOB = {"$ref": "http:server"}

    grovy.type("server", {"type": "string", "maxLength": 32}, resolve=jobs.resolve, complete=jobs.complete,
               listed_by="server.list",
               doc="an HTTP server's id (http server list)")

    @grovy.define("server.new", args={
        "root": {"$ref": "grovy:path", "description": "the folder to serve"},
        "bind": {"type": "string", "maxLength": 64, "default": "127.0.0.1",
                 "description": "the address to listen on (an IP address; 0.0.0.0 or :: for every one). Yours alone: "
                                "anyone else serves on 127.0.0.1 only"},
        "port": {"type": "integer", "minimum": 0, "maximum": 65535, "default": 0,
                 "description": "the port (0: one the system picks)"},
        "listing": {"type": "boolean", "default": False,
                    "description": "list a folder that has no index.html (else 404)"}},
        handles=True, positional=["root"], user_only_args=["bind"],
        returns={"type": "object", "required": ["server", "url", "address", "port", "state", "requests", "stop"]},
        doc="Serve a folder over HTTP (static files, GET and HEAD; no symlinks, no dotfiles), as a job: answers once "
            "the port is bound, with its url, a watch of its state, its request log (a stream) and how to stop it.")
    def new(call):
        a = call.args
        root, bind, port = a["root"], a["bind"], a["port"]
        family = _family(bind)
        if family is None:
            raise grovy.Error("invalid", f"bind: {bind!r} isn't an IP address (127.0.0.1, ::1, 0.0.0.0, ...)")
        bind = str(ipaddress.ip_address(bind))
        d, why = tree(call)
        if d != "allow":
            raise grovy.Error("denied", f"http.server.new: {root} is a folder, and the grants "
                                        f"{'ask about' if d == 'ask' else 'refuse'} something inside it ({why})"
                                        + (": serve that on its own, where you can be asked" if d == "ask" else ""),
                              {"decision": d})
        forbidden = own_folders(grovy)
        try:
            rootfd = os.open(root, DIR_FLAGS)
        except OSError as e:
            if e.errno == errno.ENOENT:
                raise grovy.Error("not_found", f"{root}: no such folder")
            if e.errno in (errno.ENOTDIR, errno.ELOOP):
                raise grovy.Error("invalid", f"{root}: not a folder")
            raise grovy.Error("failed", f"{root}: {e.strerror}", {"errno": errno.errorcode.get(e.errno, "")})
        srv = None
        try:
            if not _opened_as(rootfd, root):
                raise grovy.Error("conflict", f"{root}: changed while being opened (a symlink?): call it again")
            p = root
            while True:   # a root inside grovy's own folders is never served
                try:
                    s = os.stat(p)
                    if (s.st_dev, s.st_ino) in forbidden:
                        raise grovy.Error("invalid", f"{root}: grovy's own folder ({p}) is never served")
                except OSError:
                    pass
                if p == "/":
                    break
                p = os.path.dirname(p)
            owner = grovy.principal(call)
            if owner is None:
                raise grovy.Error("unavailable", "who you are can't be told for sure now: try again in a moment")
            try:
                _reserve(owner)
            except CapError as e:
                raise grovy.Error("unavailable", str(e))
            try:
                secret = secrets.token_hex(16)
                srv = Server((bind, port), family, rootfd, root, a["listing"], forbidden, secret, owner)
                try:
                    srv.server_bind()
                    srv.server_activate()
                except OSError as e:
                    srv.server_close()
                    where = {"address": bind, "port": port}
                    if e.errno == errno.EADDRINUSE:
                        raise grovy.Error("conflict", f"{bind} port {port} is in use already", where)
                    if e.errno == errno.EADDRNOTAVAIL:
                        raise grovy.Error("invalid", f"{bind} isn't an address of this machine", where)
                    raise grovy.Error("failed", f"can't listen on {bind} port {port}: {e.strerror}",
                                      dict(where, errno=errno.errorcode.get(e.errno, "")))
                port = srv.server_address[1]
                url = _url(bind, port, secret)
                got = jobs.new(call, {"root": root, "bind": bind, "port": port, "url": url, "listing": a["listing"]},
                               progress={"phase": "starting", "served": 0, "bytes": 0, "connections": 0,
                                         "last_request": None, "last_error": None})
            except BaseException:
                if srv is not None:
                    srv.server_close()
                _release(owner)
                raise
        except BaseException:
            if srv is None or srv.rootfd is not None:
                os.close(rootfd)
            raise
        with _handover_cv:
            _handover[got["server"]] = (srv, call)
            _handover_cv.notify_all()
        t = threading.Timer(START_WAIT + 1, unclaimed, args=(got["server"],))
        t.daemon = True
        t.start()
        return {"server": got["server"], "url": url, "address": bind, "port": port, "state": got["state"],
                "requests": got["log"], "result": got["result"], "stop": got["cancel"], "watch": got["watch"]}

    @grovy.define("server.get", args={"server": JOB}, read=True, depends=["http.server:{server}"], returns=RECORD,
                  positional=["server"],
                  doc="One HTTP server: state (starting, serving, stopped, failed, interrupted), url, requests "
                      "served, bytes sent, the last error, its request log. Watch it to follow it.")
    def get(call):
        return jobs.get(call, call.args["server"])

    @grovy.define("server.list", args={"type": "object", "properties": {
                      "where": grovy.fn(input=RECORD, doc="only those for which this twig gives true, e.g. "
                                                          "'_.state == \"serving\"'"),
                      "sort_by": grovy.fn(input=RECORD, doc="order by this twig's value, e.g. '-_.created'")}},
                  read=True, depends=["http.server"], search=SEARCH, returns={"type": "array", "items": RECORD},
                  columns=["server", "state", "url", "served", "root"],
                  doc="Your HTTP servers (all of them, for you), oldest first.")
    def list_(call):
        return grovy.where(call, jobs.list(call), label=lambda j: j.get("server"))

    @grovy.define("server.stop", args={"server": JOB}, positional=["server"], returns=RECORD,
                  doc="Stop an HTTP server: its port is closed and open connections cut; the record stays "
                      "(http server remove forgets it).")
    def stop(call):
        sid = call.args["server"]
        jobs.cancel(call, sid)
        end = time.monotonic() + 5   # until its port is closed (the job ends within TICK s)
        while time.monotonic() < end:
            v = jobs.get(call, sid)
            if v["state"] not in ("starting", "serving"):
                return v
            time.sleep(0.02)
        return jobs.get(call, sid)

    @grovy.define("server.remove", args={"server": JOB}, positional=["server"], destructive=True,
                  doc="Forget a stopped HTTP server (its request log goes with it).")
    def remove(call):
        return jobs.remove(call, call.args["server"])

    client().setup(grovy)   # http.get, http.request.send, http.download.* (after the servers: their jobs.json stays)


def client():
    """The HTTP client (plugins/_http_client.py: a module of this plugin, not a plugin of its own), loaded afresh
    with this plugin (as grovy_plugin_http_client: tests reach it there)."""
    import importlib.util
    import sys
    name = "grovy_plugin_http_client"
    spec = importlib.util.spec_from_file_location(name, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                                     "_http_client.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
