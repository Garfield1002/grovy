"""grovy's HTTP client: part of the built-in http plugin (plugins/http.py loads it; a file starting with _ is never a
plugin of its own). Requests and downloads made by grovyd on a caller's behalf, through the plugin Api only
(docs/DESIGN.md, "The HTTP client").

Commands:
    http.get {url, headers?, redirects=5, timeout=30, max_bytes=16M, insecure?}   GET it, answered once the head is
        in: {status, reason, url (the last one), method, address, redirects [{url, status, address}], headers,
        type, length (Known), content (a stream: the body), done (a promise: {bytes} once the body is whole; rejected
        if it was cut, too big or too slow), complete, and text (json too, for a JSON type) when the whole body was in
        within the call and is text of at most INLINE_MAX bytes}
    http.request.send {url, method="GET", headers?, text? | json? | from (a stream)?, ...}   the same, any method
    http.download.new {url, to, if_absent=true, headers?, redirects, timeout, max_bytes=4G, insecure?}   a job:
        {download, state, log, result, cancel, watch}; the file is written aside and placed at `to` once whole
        (a folder: the URL's last name inside it), never overwriting unless if_absent=false
    http.download.get / .list / .cancel / .remove    as for transfers

Limits (everything else is refused, never guessed):
- http and https only; no user:password in the URL; a URL of at most URL_MAX characters; no proxy (grovyd's
  environment's *_proxy variables are ignored).
- TLS is verified (system CAs, hostname, TLS 1.2+); `insecure` (no verification) is yours alone (user_only_args).
- Every hop (the URL and each redirect, at most `redirects`, MAX_REDIRECTS) is resolved once and connected to by the
  address it resolved to (pinned: a DNS answer that changes in between can't move the connection), and that
  address is authorized first as a grovy:address resource `CLASS/IP:PORT` (CLASS: public, loopback, private,
  linklocal): the built-in grants don't allow a non-public one to anyone but you and `local` (grants.py,
  restricted). A redirect's URL is authorized again too (http:url); credentials (Authorization, Cookie) are dropped
  when a redirect leaves the origin; 303 (and 301/302 after a POST) turn into a GET without a body.
- Nothing of grovy's is sent: no cookie jar, no token, a generic User-Agent ("grovy", unless you give one). You
  can't set Host, Content-Length, Transfer-Encoding, Connection and the other hop-by-hop headers.
- timeout: seconds for the address, the connection and any one read; the head must come within the call (30 s).
  A body is capped at max_bytes (a request's at most the stream limit, 100 MB; a download's 1 TB); a request body
  (text, json or a stream) at SEND_MAX. Bodies being received at once: PUMPS_OWNER per caller other than you,
  PUMPS_MAX in all.
"""
import codecs
import errno
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse

UA = "grovy"
URL_MAX = 8192
MAX_REDIRECTS = 10
TIMEOUT_MAX = 300
BODY_MAX = 100 << 20         # a request's body (a stream: grovy's own stream limit)
BODY_DEFAULT = 16 << 20
DOWNLOAD_DEFAULT = 4 << 30
DOWNLOAD_MAX = 1 << 40
SEND_MAX = 16 << 20          # bytes of a request body
INLINE_MAX = 64 << 10        # a body this small, whole within the call, is in the answer as text too
INLINE_WAIT = 5.0            # seconds the call waits for the rest of such a body before handing it to the stream
CHUNK = 64 << 10
HEADER_SHOWN = 8192          # characters of one response header kept in the answer
HEADERS_MAX = 64             # request headers a caller gives
ADDRS_TRIED = 8              # addresses of one name tried in turn
PUMPS_OWNER = 8              # bodies received at once for one caller other than you
PUMPS_MAX = 32               # ... for all of them (yours aren't counted)
GRANT_EVERY = 2.0            # seconds between two re-checks of the caller's authority while receiving
TTL = 3600                   # seconds a response's stream and promise live
REDIRECT = (301, 302, 303, 307, 308)
HOP_BY_HOP = {"host", "content-length", "transfer-encoding", "connection", "te", "upgrade", "keep-alive",
              "proxy-connection", "trailer", "expect"}
SENSITIVE = {"authorization", "cookie", "proxy-authorization"}
TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,100}")
METHOD = re.compile(r"[A-Z][A-Z0-9_-]{0,31}")
HOSTNAME = re.compile(r"[a-z0-9_]([a-z0-9_-]{0,62})(\.[a-z0-9_]([a-z0-9_-]{0,62}))*")
SAFE = "/%:@!$&'()*+,;=-._~"
ADDRESS = "grovy:address"
NAT64 = ipaddress.ip_network("64:ff9b::/96")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)

getaddrinfo = socket.getaddrinfo   # (tests replace it: a name that resolves to what they say)
cafile = None                      # (tests: a CA trusted besides the system's)

_lock = threading.Lock()
_pumps = {}                        # owner other than you -> bodies being received now


class Url:
    def __init__(self, text, scheme, host, port, target):
        self.text, self.scheme, self.host, self.port, self.target = text, scheme, host, port, target

    def origin(self):
        return self.scheme, self.host, self.port


def canon(url):
    """A URL in its one canonical form (what grants match: `https://api.github.com/**`): scheme and host
    lower-cased, an IDN host in ASCII, the default port left out, the path percent-encoded, no fragment. Raises
    ValueError saying why it can't be one."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("a URL such as https://example.com/")
    url = url.strip()
    if len(url) > URL_MAX:
        raise ValueError(f"over {URL_MAX} characters")
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in url):
        raise ValueError("it has a control character")
    if "://" not in url:
        raise ValueError("it needs http:// or https:// first")
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError as e:
        raise ValueError(str(e))
    scheme = p.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"{scheme}: only http and https")
    if "@" in p.netloc:
        raise ValueError("a user or password in the URL isn't sent: give an Authorization header instead")
    try:
        port = p.port
    except ValueError:
        raise ValueError("its port isn't a number from 1 to 65535")
    host = p.hostname or ""
    if not host:
        raise ValueError("it has no host")
    if p.netloc.startswith("["):
        if "%" in host:
            raise ValueError("an IPv6 zone (%...) isn't supported")
        try:
            host = str(ipaddress.IPv6Address(host))
        except ValueError:
            raise ValueError(f"{host}: not an IPv6 address")
        shown = f"[{host}]"
    else:
        host = host.rstrip(".")
        try:
            host = str(ipaddress.IPv4Address(host))
        except ValueError:
            try:
                host = host.encode("idna").decode("ascii").lower()
            except UnicodeError:
                raise ValueError(f"{host!r} isn't a valid host name")
            if len(host) > 253 or not HOSTNAME.fullmatch(host):
                raise ValueError(f"{host!r} isn't a valid host name")
        shown = host
    default = 443 if scheme == "https" else 80
    port = default if port is None else port
    if not 0 < port < 65536:
        raise ValueError("its port isn't a number from 1 to 65535")
    path = urllib.parse.quote(p.path or "/", safe=SAFE)
    if not path.startswith("/"):
        path = "/" + path
    path = dot_free(path)
    query = urllib.parse.quote(p.query, safe=SAFE + "?")
    target = path + ("?" + query if query else "")
    netloc = shown + ("" if port == default else f":{port}")
    return Url(f"{scheme}://{netloc}{target}", scheme, host, port, target)


def dot_free(path):
    """`.` and `..` segments (%2e too: servers decode it) resolved, as RFC 3986 says: a grant on
    https://h/pub/** isn't escaped by https://h/pub/../private."""
    segs = path.split("/")[1:]
    out = []
    for i, s in enumerate(segs):
        d = re.sub("%2e", ".", s, flags=re.I)
        last = i == len(segs) - 1
        if d == ".":
            if last:
                out.append("")
        elif d == "..":
            if out:
                out.pop()
            if last:
                out.append("")
        else:
            out.append(s)
    return "/" + "/".join(out)


def classify(ip):
    """public | loopback | private | linklocal: what an address reaches. An IPv6 form of an IPv4 address (mapped,
    6to4, NAT64, Teredo) is the IPv4 address's."""
    if ip.version == 6:
        v4 = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if v4 is None and ip in NAT64:
            v4 = ipaddress.IPv4Address(int(ip) & 0xffffffff)
        if v4 is not None:
            return classify(v4)
    if ip.is_loopback or ip.is_unspecified:   # (0.0.0.0 connects to this machine)
        return "loopback"
    if ip.is_link_local:                      # (cloud metadata: 169.254.169.254, fd00:ec2::254 is private)
        return "linklocal"
    if ip.is_global and not ip.is_multicast:
        return "public"
    return "private"


def address_value(ip, port):
    """The grovy:address resource: CLASS/IP:PORT."""
    shown = f"[{ip}]" if ip.version == 6 else str(ip)
    return f"{classify(ip)}/{shown}:{port}"


def addresses(host, port, timeout):
    """The addresses `host` resolves to (once: the connection uses one of these, never a later answer)."""
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    out = {}

    def run():
        try:
            out["r"] = getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as e:
            out["e"] = e
    t = threading.Thread(target=run, name="grovy-http-resolve", daemon=True)
    t.start()
    t.join(max(0.1, timeout))
    if t.is_alive():
        raise TimeoutError(f"looking up {host} took over {timeout:g} s")
    if "e" in out:
        raise out["e"]
    ips = []
    for fam, _t, _p, _c, sa in out.get("r") or []:
        if fam not in (socket.AF_INET, socket.AF_INET6):
            continue
        try:
            ip = ipaddress.ip_address(str(sa[0]).split("%")[0])
        except ValueError:
            continue
        if ip not in ips:
            ips.append(ip)
    return ips


def tls_context(insecure=False):
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if cafile:
        ctx.load_verify_locations(cafile)
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


class Pinned(http.client.HTTPConnection):
    """An HTTP(S) connection to `host` made to one address chosen (and authorized) beforehand: Host, SNI and the
    certificate's name are the host's; the socket goes to `ip` and nowhere else."""

    def __init__(self, url, ip, timeout, tls=None):
        super().__init__(url.host, url.port, timeout=timeout)
        self.ip, self.tls = ip, tls
        self.raw_sock = None   # (kept: http.client drops conn.sock once the answer's head is read)
        self.default_port = 443 if url.scheme == "https" else 80   # (Host: without the default port)

    def connect(self):
        sock = socket.create_connection((str(self.ip), self.port), self.timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.tls is not None:
                sock = self.tls.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise
        self.sock = self.raw_sock = sock

    def wait(self, seconds):
        """The timeout of each later read of the answer."""
        if self.raw_sock is not None:
            try:
                self.raw_sock.settimeout(seconds)
            except OSError:   # (closed: the answer was read whole, and its reader let it go)
                pass

    def close(self):
        """The connection and its answer (whose reader holds the socket open until it is closed)."""
        resp, self.resp = getattr(self, "resp", None), None
        super().close()
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


class Guard:
    """While a body is received: every TICK s, `why()` (a reason to stop: cancelled, the grant revoked, grovyd going,
    or None); once it gives one, the connection's socket is shut down, so a read blocked on a silent server returns
    at once instead of after its timeout. `reason` says why it was cut (None: it wasn't)."""
    TICK = 0.25

    def __init__(self, conn, why):
        self.conn, self.why, self.reason = conn, why, None
        self.done = threading.Event()
        threading.Thread(target=self._run, name="grovy-http-guard", daemon=True).start()

    def _run(self):
        while not self.done.wait(self.TICK):
            try:
                r = self.why()
            except Exception as e:
                r = f"{type(e).__name__}: {e}"
            if r:
                self.reason = r
                s = self.conn.raw_sock
                try:
                    if s is not None:
                        s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return

    def stop(self):
        self.done.set()


def net_error(grovy, e, what, timeout):
    """An exception met talking to a server, as the error a command gives."""
    if isinstance(e, grovy.Error):
        return e
    if isinstance(e, ssl.SSLCertVerificationError):
        return grovy.Error("failed", f"{what}: TLS: its certificate isn't trusted ({e.verify_message or e})",
                           {"tls": str(e.verify_message or e)[:300]})
    if isinstance(e, ssl.SSLError):
        return grovy.Error("failed", f"{what}: TLS: {e.reason or e}", {"tls": str(e.reason or e)[:300]})
    if isinstance(e, socket.gaierror):
        return grovy.Error("not_found", f"{what}: no such host ({e.strerror or e})")
    if isinstance(e, TimeoutError):
        return grovy.Error("unavailable", f"{what}: no answer within {timeout:g} s" if not str(e) or
                           str(e) == "timed out" else f"{what}: {e}")
    if isinstance(e, ConnectionRefusedError):
        return grovy.Error("unavailable", f"{what}: connection refused")
    if isinstance(e, http.client.IncompleteRead):
        return grovy.Error("failed", f"{what}: the answer was cut short")
    if isinstance(e, http.client.HTTPException):
        return grovy.Error("failed", f"{what}: not a valid HTTP answer ({type(e).__name__}: {str(e)[:200]})")
    if isinstance(e, OSError):
        return grovy.Error("unavailable" if e.errno in (errno.ECONNRESET, errno.ENETUNREACH, errno.EHOSTUNREACH,
                                                        errno.ECONNABORTED, errno.EPIPE) else "failed",
                           f"{what}: {e.strerror or e}")
    return grovy.Error("failed", f"{what}: {type(e).__name__}: {e}")


def headers_given(grovy, given):
    """The caller's request headers: [(name, value)], checked."""
    if given is None:
        return []
    items = []
    if isinstance(given, dict):
        items = list(given.items())
    else:
        for h in given:
            name, sep, value = h.partition(":")
            if not sep:
                raise grovy.Error("invalid", f"headers: {h[:80]!r} isn't 'Name: value'")
            items.append((name.strip(), value.strip()))
    if len(items) > HEADERS_MAX:
        raise grovy.Error("invalid", f"headers: at most {HEADERS_MAX}")
    out = []
    for k, v in items:
        if not isinstance(v, str):
            raise grovy.Error("invalid", f"headers: {k}: a string")
        if not TOKEN.fullmatch(k):
            raise grovy.Error("invalid", f"headers: {k[:80]!r} isn't a header name")
        if k.lower() in HOP_BY_HOP:
            raise grovy.Error("invalid", f"headers: {k} is set by grovy itself (the URL says the host; the body "
                                         "its length)")
        if any(c in v for c in "\r\n\0") or len(v) > 8192:
            raise grovy.Error("invalid", f"headers: {k}: a value of one line, at most 8192 characters")
        try:
            v.encode("latin-1")
        except UnicodeEncodeError:
            raise grovy.Error("invalid", f"headers: {k}: only Latin-1 characters (percent-encode the rest)")
        out.append((k, v))
    return out


def has(headers, name):
    return any(k.lower() == name for k, _ in headers)


def headers_shown(msg):
    """A response's headers as {lower-cased name: value}: a repeated one joined with ", " (Set-Cookie: one a line)."""
    out = {}
    for k, v in msg.items():
        k = str(k).lower()
        v = str(v)
        if len(v) > HEADER_SHOWN:
            v = v[:HEADER_SHOWN] + "..."
        out[k] = v if k not in out else out[k] + ("\n" if k == "set-cookie" else ", ") + v
    return out


def unknown(reason):
    return {"$unknown": {"reason": reason}}


def fetch(grovy, call, url, method, headers, body, redirects, timeout, deadline=None, insecure=False, log=None):
    """Send the request, following up to `redirects` redirects: (connection, response, final Url, hops, method).
    Each hop's address is authorized before it is connected to (the first hop's URL was already, by the
    dispatcher; every later one's is too). Raises grovy.Error."""
    u = canon(url)
    hops = []
    tls = None
    for n in range(redirects + 1):
        if u.scheme == "https" and tls is None:
            tls = tls_context(insecure)
        conn, resp, addr = hop(grovy, call, u, n == 0, method, headers, body, timeout, deadline,
                               tls if u.scheme == "https" else None)
        hops.append({"url": u.text, "status": resp.status, "address": addr})
        if log is not None:
            log({"hop": n, "method": method, "url": u.text, "address": addr, "status": resp.status})
        loc = resp.getheader("Location")
        if resp.status not in REDIRECT or loc is None or redirects == 0:
            return conn, resp, u, hops, method
        if n == redirects:
            conn.close()
            raise grovy.Error("failed", f"more than {redirects} redirects (the last to {loc[:300]})",
                              {"redirects": hops})
        try:   # (what a redirect says is a few bytes; never more than a little is read from it)
            conn.wait(min(timeout, 2.0))
            resp.read1(CHUNK)
        except Exception:
            pass
        conn.close()
        try:
            nu = canon(urllib.parse.urljoin(u.text, loc))
        except ValueError as e:
            raise grovy.Error("failed", f"redirected to {loc[:300]!r}, which can't be followed: {e}",
                              {"redirects": hops})
        if (resp.status == 303 and method != "HEAD") or (resp.status in (301, 302) and method == "POST"):
            method, body = "GET", None
            headers = [(k, v) for k, v in headers if k.lower() not in ("content-type", "content-encoding")]
        if nu.origin() != u.origin():
            headers = [(k, v) for k, v in headers if k.lower() not in SENSITIVE]
        u = nu
    raise AssertionError("unreachable")


def hop(grovy, call, u, first, method, headers, body, timeout, deadline, tls):
    """One request to one URL: resolved once, each address authorized before it is connected to."""
    def limit():
        if deadline is None:
            return timeout
        left = deadline - time.monotonic()
        if left <= 0.2:
            raise grovy.Error("unavailable", f"{u.text}: no answer before the call's deadline (a big or slow one: "
                                             "http download new)")
        return min(timeout, left)
    try:
        ips = addresses(u.host, u.port, limit())
    except grovy.Error:
        raise
    except Exception as e:
        raise net_error(grovy, e, u.host, timeout)
    if not ips:
        raise grovy.Error("not_found", f"{u.host}: no address")
    refused, failed = [], []
    for ip in ips[:ADDRS_TRIED]:
        addr = address_value(ip, u.port)
        res = [(ADDRESS, addr)] if first else [("http:url", u.text), (ADDRESS, addr)]
        d, why = grovy.authorize(call, res)
        if d != "allow":
            refused.append((addr, d, why))
            continue
        conn = Pinned(u, ip, limit(), tls)
        try:
            conn.connect()
        except ssl.SSLError as e:   # (a certificate is the host's: another address won't do better)
            conn.close()
            raise net_error(grovy, e, u.host, timeout)
        except OSError as e:
            conn.close()
            failed.append((addr, e))
            continue
        try:
            conn.putrequest(method, u.target)
            if not has(headers, "user-agent"):
                conn.putheader("User-Agent", UA)
            for k, v in headers:
                conn.putheader(k, v)
            if body is not None:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            conn.wait(limit())
            resp = conn.resp = conn.getresponse()
        except BaseException as e:
            conn.close()
            if isinstance(e, Exception):
                raise net_error(grovy, e, u.text, timeout)
            raise
        return conn, resp, addr
    if refused and not failed:
        addr, d, why = refused[0]
        raise grovy.Error("denied", f"{call.name}: not allowed to connect to {u.host} at {addr} ({why})"
                          + (" (it needs your OK, which can't be asked in the middle of a request: allow it in "
                             "grants)" if d == "ask" else ""), {"address": addr, "decision": d})
    addr, e = failed[0]
    err = net_error(grovy, e, f"{u.host} ({addr})", timeout)
    raise grovy.Error(err.code, err.message, {"address": addr, "tried": len(failed)})


def text_of(ctype, data):
    """The body as text (a text type, or none and UTF-8 without NUL), else None."""
    mime, _, params = (ctype or "").partition(";")
    mime = mime.strip().lower()
    textual = (mime.startswith("text/") or mime.endswith(("+json", "+xml", "/json", "/xml", "/javascript",
                                                         "/ecmascript", "/x-www-form-urlencoded")))
    if mime and not textual:
        return None
    charset = "utf-8"
    m = re.search(r"charset=\"?([A-Za-z0-9._-]{1,40})", params, re.I)
    if m:
        try:
            charset = codecs.lookup(m.group(1)).name
        except LookupError:
            pass
    try:
        t = bytes(data).decode(charset)
    except (UnicodeDecodeError, LookupError):
        return None
    if not mime and "\0" in t:
        return None
    return t


def length_of(resp):
    """What Content-Length says (a HEAD's too, whose body is empty), else unknown."""
    v = resp.getheader("Content-Length")
    try:
        n = int(v) if v is not None and v.strip().isdigit() else None
    except ValueError:
        n = None
    if n is None or resp.chunked:
        return unknown("the server didn't say (no Content-Length)")
    return n


def is_json(ctype):
    mime = (ctype or "").partition(";")[0].strip().lower()
    return mime == "application/json" or mime.endswith("+json")


def _reserve(grovy, owner):
    if owner == "user":
        return
    with _lock:
        if _pumps.get(owner, 0) >= PUMPS_OWNER:
            raise grovy.Error("unavailable", f"{PUMPS_OWNER} of your answers are still being received: wait for one "
                                             "(its done promise), or remove its content stream")
        if sum(_pumps.values()) >= PUMPS_MAX:
            raise grovy.Error("unavailable", f"{PUMPS_MAX} answers are being received already: try again later")
        _pumps[owner] = _pumps.get(owner, 0) + 1


def _release(owner):
    if owner == "user":
        return
    with _lock:
        n = _pumps.get(owner, 0) - 1
        if n > 0:
            _pumps[owner] = n
        else:
            _pumps.pop(owner, None)


def open_dir(path):
    """A folder's descriptor, walked from / without following any link (the path is canonical: a link swapped in
    since grants saw it is refused)."""
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in [p for p in path.split("/") if p]:
            nfd = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def url_name(u):
    """The last name of a URL's path, decoded, if it is a plain file name (else None)."""
    last = urllib.parse.unquote(u.target.split("?", 1)[0].rsplit("/", 1)[-1])
    if not last or last in (".", "..") or last.startswith(".") or "/" in last or "\0" in last or len(last) > 255 \
            or any(ord(c) < 0x20 for c in last):
        return None
    return last


# ------------------------------------------------------------------------------------------------- the commands
KNOWN_INT = {"type": ["integer", "object"], "description": "a number, or {\"$unknown\": {reason}} while not known"}
HANDLE = {"type": ["object", "null"]}
CALLABLE = {"type": "object", "required": ["cmd", "args"], "properties": {"cmd": {"type": "string"},
                                                                         "args": {"type": "object"}}}
HEADERS = {"type": ["object", "array"], "additionalProperties": {"type": "string", "maxLength": 8192},
           "items": {"type": "string", "maxLength": 8300}, "maxItems": HEADERS_MAX, "default": {},
           "description": "request headers: {\"Name\": \"value\"} or [\"Name: value\"] (no Host, Content-Length "
                          "or other hop-by-hop ones; User-Agent is \"grovy\" unless given)"}
RESPONSE = {"type": "object", "required": ["status", "url", "headers", "content", "done"], "properties": {
    "status": {"type": "integer"}, "reason": {"type": "string"}, "url": {"type": "string"},
    "method": {"type": "string"}, "address": {"type": "string", "description": "CLASS/IP:PORT connected to"},
    "redirects": {"type": "array", "description": "the hops before the last: {url, status, address}"},
    "headers": {"type": "object", "additionalProperties": {"type": "string"}},
    "type": {"type": ["string", "null"]},
    "length": dict(KNOWN_INT, format="bytes", description="Content-Length (unknown when not given)"),
    "content": HANDLE, "done": HANDLE, "complete": {"type": "boolean"},
    "text": {"type": "string", "format": "text"}, "json": {}}}
STATE = {"enum": ["queued", "running", "done", "failed", "cancelled", "interrupted"]}
RECORD = {"type": "object", "required": ["download", "state", "url", "to", "bytes", "total"], "properties": {
    "download": {"type": "string"}, "state": STATE, "who": {"type": ["string", "null"]},
    "created": {"type": ["number", "null"], "format": "time"},
    "started": {"type": ["number", "null"], "format": "time"},
    "ended": {"type": ["number", "null"], "format": "time"},
    "url": {"type": "string"}, "to": {"type": "string"}, "if_absent": {"type": "boolean"},
    "headers": {"type": ["object", "array"]}, "redirects": {"type": "integer"},
    "timeout": {"type": "number", "format": "duration"}, "max_bytes": {"type": "integer", "format": "bytes"},
    "insecure": {"type": "boolean"},
    "phase": {"type": "string"}, "status": {"type": ["integer", "null"]}, "final_url": {"type": ["string", "null"]},
    "address": {"type": ["string", "null"]}, "type": {"type": ["string", "null"]},
    "bytes": dict(KNOWN_INT, format="bytes"), "total": dict(KNOWN_INT, format="bytes"),
    "error": {"type": ["object", "null"]}, "log": HANDLE, "result": HANDLE, "watch": CALLABLE, "cancel": CALLABLE,
    "log_full": {"type": "string"}}}


def common_args(max_default, max_max):
    return {"type": "object", "required": ["url"], "properties": {
        "url": {"$ref": "http:url", "description": "an http:// or https:// URL"},
        "headers": HEADERS,
        "redirects": {"type": "integer", "minimum": 0, "maximum": MAX_REDIRECTS, "default": 5,
                      "description": "redirects followed (0: the redirect is the answer); each hop is checked again"},
        "timeout": {"type": "number", "minimum": 0.1, "maximum": TIMEOUT_MAX, "default": 30,
                    "description": "seconds for the lookup, the connection, and any one read", "format": "duration"},
        "max_bytes": {"type": "integer", "minimum": 0, "maximum": max_max, "default": max_default, "format": "bytes",
                      "description": "the most body bytes taken (more: it fails)"},
        "insecure": {"type": "boolean", "default": False,
                     "description": "don't verify TLS certificates. Yours alone: nobody else may give it"},
    }}


def search_hits(result, q):
    """search.find's downloads (docs/DESIGN.md, "Search"): every word in its URL, file or state."""
    out = []
    for d in result:
        score = q.match(d.get("url"), d.get("to"), d.get("state"), d["download"], "download")
        if score:
            out.append({"kind": "download", "title": f"{d.get('url')} → {d.get('to')}", "score": score,
                        "id": "download:" + d["download"], "snippet": f"{d['download']} · {d.get('state')}",
                        "data": {"download": d["download"], "state": d.get("state")},
                        "actions": [{"label": "details", "cmd": "http.download.get", "args": {"download": d["download"]}},
                                    {"label": "cancel", "cmd": "http.download.cancel",
                                     "args": {"download": d["download"]}}]})
    return out


SEARCH = {"kinds": ["download"], "args": lambda q: {}, "hits": search_hits, "budget": 3}


def setup(grovy):
    def check_url(value, call):
        try:
            return canon(value).text
        except ValueError as e:
            raise grovy.Error("invalid", f"url: {e}")

    grovy.type("url", {"type": "string", "maxLength": URL_MAX}, resolve=check_url,
               doc="an http(s) URL, canonical (grants name it: http.get(https://api.github.com/**))")

    def body_of(call, a, headers):
        given = [k for k in ("text", "json", "from") if k in a]
        if len(given) > 1:
            raise grovy.Error("invalid", f"one body: {', '.join(given)} given")
        if not given:
            return None, headers
        if given[0] == "text":
            body = a["text"].encode("utf-8")
            ctype = "text/plain; charset=utf-8"
        elif given[0] == "json":
            body = json.dumps(a["json"], ensure_ascii=False).encode("utf-8")
            ctype = "application/json"
        else:
            body, ctype = read_stream(call, a["from"]), "application/octet-stream"
        if len(body) > SEND_MAX:
            raise grovy.Error("invalid", f"the body is over {SEND_MAX} bytes", {"max": SEND_MAX})
        if not has(headers, "content-type"):
            headers = headers + [("Content-Type", ctype)]
        return body, headers

    def read_stream(call, sid):
        import base64
        out, off = bytearray(), 0
        while True:
            left = call.deadline - time.monotonic() - 3
            if left <= 0:
                raise grovy.Error("unavailable", f"stream {sid} didn't end in time ({off} bytes so far): finish it "
                                                 "first")
            got = grovy.call("stream.get", {"stream": sid, "from": off, "wait": min(left, 10)}, caller=call.caller)
            out += base64.b64decode(got["data"])
            if len(out) > SEND_MAX:
                raise grovy.Error("invalid", f"stream {sid}: over {SEND_MAX} bytes, more than a request sends",
                                  {"max": SEND_MAX})
            off = got["next"]
            if got.get("state") == "failed":
                err = got.get("error")
                raise grovy.Error("failed", f"stream {sid} failed: "
                                            f"{err.get('message') if isinstance(err, dict) else err}")
            if got.get("eof"):
                return bytes(out)

    def still(call):
        try:
            return grovy.authorized(call)
        except RuntimeError:   # unloaded: grovyd is going
            return False

    def revoked(call, cancelled=None):
        """A Guard's why: "cancelled" (`cancelled()`: a job's), "revoked" once the call's authority no longer holds
        (checked every GRANT_EVERY s; grovyd going counts)."""
        last = [time.monotonic()]

        def why():
            if cancelled is not None and cancelled():
                return "cancelled"
            if time.monotonic() - last[0] >= GRANT_EVERY:
                last[0] = time.monotonic()
                if not still(call):
                    return "revoked"
            return None
        return why

    def request(call, method):
        a = call.args
        if not METHOD.fullmatch(method):
            raise grovy.Error("invalid", f"method: {method[:40]!r} isn't an HTTP method (GET, POST, ...)")
        if method == "CONNECT":
            raise grovy.Error("invalid", "method: CONNECT isn't supported")
        headers = headers_given(grovy, a.get("headers"))
        body, headers = body_of(call, a, headers)
        owner = grovy.principal(call)
        if owner is None:
            raise grovy.Error("unavailable", "who you are can't be told for sure now: try again in a moment")
        _reserve(grovy, owner)
        handed = False
        conn = None
        try:
            timeout, limit = float(a["timeout"]), a["max_bytes"]
            deadline = call.deadline - 1.5
            conn, resp, u, hops, method = fetch(grovy, call, a["url"], method, headers, body, a["redirects"], timeout,
                                                deadline, a.get("insecure", False))
            ctype = resp.getheader("Content-Type")
            declared = resp.length
            if declared is not None and declared > limit:
                raise grovy.Error("invalid", f"{u.text}: its body is {declared} bytes, over max_bytes ({limit})",
                                  {"length": declared, "max": limit})
            # what comes within a few seconds (a small body: all of it), here; the rest on a thread of its own
            data, complete, err = bytearray(), False, None
            until = min(deadline, time.monotonic() + INLINE_WAIT)
            while len(data) <= INLINE_MAX:
                left = until - time.monotonic()
                if left <= 0.05:
                    break
                try:
                    conn.wait(min(timeout, left))
                    b = resp.read1(CHUNK)
                except TimeoutError:
                    if left >= timeout:   # the read's own timeout, not the call's: it failed
                        err = net_error(grovy, TimeoutError(), u.text, timeout)
                    break
                except Exception as e:
                    err = net_error(grovy, e, u.text, timeout)
                    break
                if not b:
                    complete = True
                    if resp.length:   # (what Content-Length said is still missing)
                        err = grovy.Error("failed", f"{u.text}: the answer was cut short "
                                                    f"({len(data)} of {declared} bytes)")
                    break
                data += b
                if len(data) > limit:
                    err = grovy.Error("invalid", f"{u.text}: its body is over max_bytes ({limit})", {"max": limit})
                    del data[limit:]
                    break
            name = url_name(u) or "body"
            stream = grovy.stream(name=name, type=(ctype or "application/octet-stream")[:100], ttl=TTL, caller=call)
            promise = grovy.promise(caller=call, ttl=TTL)
            if data:
                stream.write(bytes(data))
            out = {"status": resp.status, "reason": resp.reason or "", "url": u.text, "method": method,
                   "address": hops[-1]["address"], "redirects": hops[:-1], "headers": headers_shown(resp.msg),
                   "type": ctype, "length": length_of(resp),
                   "content": stream.handle, "done": promise.handle, "complete": complete and err is None}
            if err is not None:
                stream.close(error=err.message)
                promise.reject(err.code, err.message)
            elif complete:
                stream.close()
                promise.resolve({"bytes": len(data)})
                t = text_of(ctype, data) if len(data) <= INLINE_MAX else None
                if t is not None:
                    out["text"] = t
                    if is_json(ctype):
                        try:
                            out["json"] = json.loads(t)
                        except ValueError:
                            pass
            else:
                th = threading.Thread(target=pump, args=(call, conn, resp, stream, promise, len(data), limit,
                                                         timeout, owner, u.text), name="grovy-http-body",
                                      daemon=True)
                th.start()
                handed = True
            return out
        finally:
            if not handed:
                if conn is not None:
                    conn.close()
                _release(owner)

    def pump(call, conn, resp, stream, promise, got, limit, timeout, owner, url):
        """The rest of a body into its stream, until it ends, fails, is too big, the stream is removed, or the
        caller's authority goes."""
        err = None
        guard = Guard(conn, revoked(call))
        try:
            conn.wait(timeout)
            while True:
                try:
                    b = resp.read1(CHUNK)
                except Exception as e:
                    b, err = b"", None if guard.reason else net_error(grovy, e, url, timeout)
                if guard.reason:
                    err = grovy.Error("denied", f"{url}: no longer allowed (the grant was revoked)")
                    break
                if err is not None:
                    break
                if not b:
                    if resp.length:
                        err = grovy.Error("failed", f"{url}: the answer was cut short ({got} bytes)")
                    break
                if got + len(b) > limit:
                    stream.write(b[:limit - got])
                    err = grovy.Error("invalid", f"{url}: its body is over max_bytes ({limit})", {"max": limit})
                    break
                stream.write(b)   # (raises once the stream is removed or its origin revoked: then it stops)
                got += len(b)
        except Exception as e:
            err = e if isinstance(e, grovy.Error) else grovy.Error("failed", f"{url}: {type(e).__name__}: {e}")
        finally:
            guard.stop()
            conn.close()
            _release(owner)
        for f in ((lambda: stream.close(error=err.message)) if err else stream.close,
                  (lambda: promise.reject(err.code, err.message)) if err else
                  (lambda: promise.resolve({"bytes": got}))):
            try:
                f()
            except Exception:
                pass

    get_args = common_args(BODY_DEFAULT, BODY_MAX)
    send_args = common_args(BODY_DEFAULT, BODY_MAX)

    @grovy.define("get", args=get_args, positional=["url"], user_only_args=["insecure"], handles=True,
                  returns=RESPONSE,
                  doc="Fetch a URL (GET): its status, headers and body (content: a stream; text too when small). "
                      "Addresses of this machine or your network need a grant for anyone but you and your terminal.")
    def get(call):
        return request(call, "GET")

    send_args["properties"].update({
        "method": {"type": "string", "maxLength": 32, "default": "GET", "description": "GET, POST, PUT, ..."},
        "text": {"type": "string", "maxLength": SEND_MAX, "description": "the body: text (UTF-8)"},
        "json": {"description": "the body: this value as JSON (Content-Type application/json unless given)"},
        "from": {"$ref": "grovy:stream", "description": "the body: a stream's bytes (it must end within the call)"},
    })

    @grovy.define("request.send", args=send_args, positional=["url"], user_only_args=["insecure"], handles=True,
                  returns=RESPONSE,
                  doc="An HTTP request (any method, headers, a body from text, json or a stream): answered with the "
                      "status, headers and body (content: a stream) once the head is in.")
    def send(call):
        return request(call, str(call.args.get("method") or "GET").upper())

    # ---------------------------------------------------------------------------------------------- downloads
    def run(ctx):
        call = ctx.context
        if call is None:
            raise ctx.Failed("its call is gone")
        a = ctx.args
        to = a["to"]
        folder, name = os.path.split(to)
        try:
            dfd = open_dir(folder)
        except OSError as e:
            raise ctx.Failed(f"{folder}: {e.strerror}", code="not_found" if e.errno == errno.ENOENT else "failed")
        conn = fd = tmp = guard = None
        try:
            headers = headers_given(grovy, a.get("headers"))
            timeout, limit = float(a["timeout"]), a["max_bytes"]
            ctx.progress(phase="connecting")
            try:
                conn, resp, u, hops, _ = fetch(grovy, call, a["url"], "GET", headers, None, a["redirects"], timeout,
                                               None, a.get("insecure", False), log=ctx.log)
            except grovy.Error as e:
                raise ctx.Failed(e.message, e.data if isinstance(e.data, dict) else None, code=e.code)
            ctype = resp.getheader("Content-Type")
            declared = resp.length
            ctx.progress(status=resp.status, final_url=u.text, address=hops[-1]["address"], type=ctype,
                         total=length_of(resp))
            if not 200 <= resp.status < 300:
                code = {404: "not_found", 410: "not_found", 401: "denied", 403: "denied"}.get(resp.status, "failed")
                raise ctx.Failed(f"{u.text}: {resp.status} {resp.reason}: nothing saved", {"status": resp.status},
                                 code=code)
            if declared is not None and declared > limit:
                raise ctx.Failed(f"{u.text}: {declared} bytes, over max_bytes ({limit}): nothing saved",
                                 code="invalid")
            if a["if_absent"] and _there(dfd, name):
                raise ctx.Failed(f"{to} exists already: nothing saved", code="conflict")
            ctx.progress(phase="receiving")
            tname = ctx.partial_name(name)
            fd = os.open(tname, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                         0o666, dir_fd=dfd)
            tmp = tname
            ctx.partial(os.path.join(folder, tname))
            got = 0
            conn.wait(timeout)
            guard = Guard(conn, revoked(call, ctx.cancelled))
            while True:
                try:
                    b = resp.read1(CHUNK)
                except Exception as e:
                    b, err = b"", None if guard.reason else net_error(grovy, e, u.text, timeout)
                    if err is not None:
                        raise ctx.Failed(err.message, code=err.code)
                if guard.reason == "cancelled":
                    raise ctx.Cancelled()
                if guard.reason:
                    raise ctx.Failed("no longer allowed: the grant was revoked", code="denied")
                if not b:
                    if resp.length:
                        raise ctx.Failed(f"{u.text}: the answer was cut short ({got} of {declared} bytes)")
                    break
                if got + len(b) > limit:
                    raise ctx.Failed(f"{u.text}: over max_bytes ({limit})", code="invalid")
                view = memoryview(b)
                while view:
                    view = view[os.write(fd, view):]
                got += len(b)
                ctx.progress(bytes=got)
            ctx.progress(phase="placing", bytes=got)
            os.fsync(fd)
            os.close(fd)
            fd = None
            if a["if_absent"]:   # placed only if nothing is there, even something that appeared meanwhile
                try:
                    os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
                except FileExistsError:
                    raise ctx.Failed(f"{to} exists already: nothing saved", code="conflict")
                os.unlink(tmp, dir_fd=dfd)
            else:
                try:
                    os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
                except IsADirectoryError:
                    raise ctx.Failed(f"{to} is a folder: nothing saved", code="conflict")
            tmp = None
            ctx.settled(os.path.join(folder, tname))
            try:
                os.fsync(dfd)
            except OSError:
                pass
            ctx.log({"placed": to, "bytes": got})
            return {"bytes": got, "to": to, "url": u.text, "status": resp.status}
        except OSError as e:
            raise ctx.Failed(f"{to}: {e.strerror or e}", {"errno": errno.errorcode.get(e.errno, "")})
        finally:
            if guard is not None:
                guard.stop()
            if fd is not None:
                os.close(fd)
            if tmp is not None:
                try:
                    os.unlink(tmp, dir_fd=dfd)
                except OSError:
                    pass
                ctx.settled(os.path.join(folder, tmp))
            if conn is not None:
                conn.close()
            os.close(dfd)

    def _there(dfd, name):
        try:
            os.stat(name, dir_fd=dfd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False

    def present(view, record):
        if view.get("state") == "interrupted" and isinstance(view.get("bytes"), int):
            view["bytes"] = unknown("grovyd stopped while it was receiving: the partial file was removed")
        return view

    jobs = grovy.jobs("download", run, running=4, prefix="http.download", present=present)
    JOB = {"$ref": "http:download"}
    grovy.type("download", {"type": "string", "maxLength": 32}, resolve=jobs.resolve, complete=jobs.complete,
               listed_by="download.list", doc="a download's id (http download list)")

    dl_args = common_args(DOWNLOAD_DEFAULT, DOWNLOAD_MAX)
    dl_args["required"].append("to")
    dl_args["properties"].update({
        "to": {"$ref": "grovy:path", "description": "the file to make (an existing folder: the URL's last name "
                                                    "inside it)"},
        "if_absent": {"type": "boolean", "default": True,
                      "description": "only if nothing is there (checked first and when it is placed); false "
                                     "replaces a file"}})

    @grovy.define("download.new", args=dl_args, positional=["url", "to"], user_only_args=["insecure"], handles=True,
                  returns={"type": "object", "required": ["download", "state", "log", "result", "cancel"]},
                  doc="Download a URL to a file, as a job: answers at once with its id, a watch of its state (bytes, "
                      "total), its log (a stream), its result (a promise) and how to cancel it. The file appears "
                      "only once whole.")
    def dl_new(call):
        a = call.args
        to = a["to"]
        u = canon(a["url"])
        try:
            st = os.lstat(to)
        except FileNotFoundError:
            st = None
        except OSError as e:
            raise grovy.Error("failed", f"{to}: {e.strerror}")
        if st is not None and os.path.isdir(to) and not os.path.islink(to):
            name = url_name(u)
            if name is None:
                raise grovy.Error("invalid", f"{to} is a folder, and the URL has no file name to give the file "
                                             "there: give the file's own path")
            to = os.path.join(to, name)
            d, why = grovy.authorize(call, [("grovy:path", to)])
            if d != "allow":
                raise grovy.Error("denied", f"http.download.new: {to}: not allowed ({why})", {"decision": d})
            try:
                st = os.lstat(to)
            except FileNotFoundError:
                st = None
        if st is not None and (a["if_absent"] or os.path.isdir(to)):
            raise grovy.Error("conflict", f"{to} exists already" if a["if_absent"] else f"{to} is a folder",
                              {"to": to})
        if not os.path.isdir(os.path.dirname(to)):
            raise grovy.Error("not_found", f"{os.path.dirname(to)}: no such folder")
        headers_given(grovy, a.get("headers"))   # (refused now, not in the job)
        return jobs.new(call, {"url": u.text, "to": to, "if_absent": a["if_absent"], "headers": a.get("headers") or {},
                               "redirects": a["redirects"], "timeout": a["timeout"], "max_bytes": a["max_bytes"],
                               "insecure": a.get("insecure", False)},
                        progress={"phase": "queued", "status": None, "final_url": None, "address": None,
                                  "type": None, "bytes": 0, "total": unknown("not connected yet")},
                        context=call)

    @grovy.define("download.get", args={"download": JOB}, read=True, depends=["http.download:{download}"],
                  returns=RECORD, positional=["download"],
                  doc="One download: state, bytes, total (unknown until the server says), status, its log and "
                      "result. Watch it to follow it.")
    def dl_get(call):
        return jobs.get(call, call.args["download"])

    @grovy.define("download.list", args={"type": "object", "properties": {
                      "where": grovy.fn(input=RECORD, doc="only those for which this twig gives true"),
                      "sort_by": grovy.fn(input=RECORD, doc="order by this twig's value, e.g. '-_.created'")}},
                  read=True, depends=["http.download"], returns={"type": "array", "items": RECORD}, search=SEARCH,
                  columns=["download", "state", "bytes", "total", "url", "to"],
                  doc="Your downloads (all of them, for you), oldest first.")
    def dl_list(call):
        return grovy.where(call, jobs.list(call), label=lambda j: j.get("download"))

    @grovy.define("download.cancel", args={"download": JOB}, positional=["download"], returns=RECORD,
                  doc="Stop a download: the partial file is removed, nothing is placed.")
    def dl_cancel(call):
        return jobs.cancel(call, call.args["download"])

    @grovy.define("download.remove", args={"download": JOB}, positional=["download"], destructive=True,
                  doc="Forget a finished download (its file stays).")
    def dl_remove(call):
        return jobs.remove(call, call.args["download"])
