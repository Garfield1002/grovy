"""Calling grovy's commands from Python: `grovy.call(name, **args)` (re-exported by grovy.py) and what the CLI uses.

Over the daemon's Unix socket (`{"type": "cmd"}`, grovyd.SockHandler._cmd): inside a session its own socket, which is
what says who is calling (GROVY_SESSION in the message is never who you are). It also says how long it will wait,
so a call a grant holds for your OK on the phone is answered before the caller gives up. Unlike scriptlib's live
widgets, these raise: a command's failure is the caller's to handle. Cheap to import (json, os, socket).
"""
import os

from . import client


class CommandError(Exception):
    """A command failed. `code` is one of invalid, not_found, denied, conflict, unavailable, failed; `message` says
    what to do about it; `data` is detail a program can use (e.g. the expected schema for `invalid`)."""

    EXIT = {"invalid": 2, "not_found": 3, "denied": 4, "conflict": 5, "unavailable": 6, "failed": 1, "gone": 7}

    def __init__(self, code, message, data=None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.data = code, message, data

    @property
    def exit_code(self):
        return self.EXIT.get(self.code, 1)


TIMEOUT_MAX = 7 * 24 * 3600
CWD = None   # the folder calls say they run in (a relative path's base): None is this process's; the REPL's `cd` sets it


def _cwd():
    if CWD is not None:
        return CWD
    return os.getcwd()


def check_timeout(t):
    """A wait the caller picked: a finite number of seconds, more than 0 (a week at most)."""
    import math
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or not 0 < t <= TIMEOUT_MAX:
        raise CommandError("invalid", f"timeout: a number of seconds, more than 0 and at most {TIMEOUT_MAX}, not {t!r}")
    return float(t)


def _session():
    s = os.environ.get("GROVY_SESSION") or os.environ.get("CCS_SESSION")
    return s or None


def request(msg, timeout=30.0, on_ask=None):
    """One socket `cmd` message. `on_ask(info)`: told when the call is held for your OK on the phone (an ask grant):
    {id, command, why, note}, while it keeps waiting."""
    msg = dict(msg, type="cmd", session=_session(), timeout=timeout)
    try:
        msg["cwd"] = _cwd()
    except OSError:
        pass
    interim = None
    if on_ask is not None:
        msg["progress"] = True

        def interim(m):
            if set(m) == {"asking"}:
                on_ask(m["asking"] if isinstance(m["asking"], dict) else {})
                return True
            return False
    try:
        reply = client.sock_request(msg, timeout=timeout, **({"interim": interim} if interim else {}))
    except TimeoutError:   # the command may still be running: only the wait is over
        raise CommandError("unavailable", f"no answer within {timeout:g}s (it may still finish: wait longer with "
                                          "--timeout, or timeout= in grovy.call)")
    except OSError as e:
        raise CommandError("unavailable", f"grovyd isn't reachable ({e.strerror or e}): is it running? (grovy doctor)")
    except ValueError:
        raise CommandError("failed", "grovyd sent an answer that isn't JSON")
    if not isinstance(reply, dict):
        raise CommandError("unavailable", "grovyd closed the connection without answering")
    return reply


def call(name, args=None, /, *, timeout=30.0, machine=None, on_ask=None, **kwargs):
    """Run one of grovy's commands and return its result: `grovy.call("session.list")`,
    `grovy.call("session.rename", session="t1", name="t2")` (the command's own `name`, not this one's: the first two
    parameters are positional only), or the arguments as a dict: `grovy.call("x.set", {"timeout": 5})` for an argument
    named like an option here. Raises CommandError. `timeout` (seconds) is yours to pick: how long to wait.
    `machine`: run it on another machine (a peer, `pc`); a session or page named `pc:...` goes there by itself.
    `on_ask(info)`: called if a grant holds the call for your OK on the phone (it keeps waiting, up to `timeout`)."""
    if args is not None and not isinstance(args, dict):
        raise TypeError("args: a dict of named arguments")
    args = dict(args or {}, **kwargs)
    msg = {"name": name, "args": args, **({"machine": machine} if machine is not None else {})}
    reply = request(msg, timeout=check_timeout(timeout), **({"on_ask": on_ask} if on_ask else {}))
    err = reply.get("error")
    if isinstance(err, dict):
        raise CommandError(err.get("code") or "failed", err.get("message") or "", err.get("data"))
    if "result" not in reply:
        raise CommandError("failed", "grovyd's answer had no result")
    return reply["result"]


def complete(type_name, prefix="", timeout=2.0, machine=None):
    """Candidates for a domain type (`grovy:session`), for tab completion. [] when grovyd isn't there."""
    try:
        got = request({"complete": type_name, "prefix": prefix, **({"machine": machine} if machine else {})},
                      timeout=timeout).get("result")
    except CommandError:
        return []
    return got if isinstance(got, list) else []


# ------------------------------------------------------------------ objects (grovylib/objects.py)
def watch(name=None, args=None, /, *, handle=None, min_interval=0, timeout=None, spec=None, map=None, filter=None,  # noqa: A002
          machine=None, **kwargs):
    """Follow a watch: `for m in grovy.watch("session.get", session="t1"): ...`, or `grovy.watch(handle=h)` for a
    cell, stream or promise handle ({"$stream": id}, ...). Yields each "changed": {"version", "result"} for a read
    command, {"version", "value"} for a handle, {"version", "error"} when it can't be read. The first comes at once;
    changes while you weren't reading are one. Ends when the watch does (its object removed, no longer allowed);
    `timeout`: stop after that many seconds (None: never). `min_interval`: at most one message per that many seconds.
    Raises CommandError if it can't be watched. Close the generator (or break out of the loop) to stop.
    `map` / `filter` (twig, run in grovyd: only output changes are sent) and `spec` (a watch spec: {"zip": [...]},
    {"every": "5m"}, ...; DESIGN.md → "Derived watches with twig") compose watches on the server. A command's own
    arguments named map, filter, spec or machine go in `args`. `machine`: a read command on another machine."""
    import json
    import socket
    from . import core
    msg = {"type": "watch", "session": _session(), "min": min_interval}
    try:
        msg["cwd"] = _cwd()
    except OSError:
        pass
    if machine is not None:
        msg["machine"] = machine
    if map is not None:
        msg["map"] = map
    if filter is not None:
        msg["filter"] = filter
    if spec is not None:
        msg["spec"] = spec
    elif handle is not None:
        msg["handle"] = handle
    else:
        if args is not None and not isinstance(args, dict):
            raise TypeError("args: a dict of named arguments")
        msg["cmd"], msg["args"] = name, dict(args or {}, **kwargs)
    deadline = None if timeout is None else __import__("time").monotonic() + check_timeout(timeout)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(10)
        s.connect(core.sock_path())
        s.sendall(json.dumps(msg).encode() + b"\n")
    except OSError as e:
        s.close()
        raise CommandError("unavailable", f"grovyd isn't reachable ({e.strerror or e}): is it running? (grovy doctor)")

    def lines():
        import time
        buf = b""
        try:
            while True:
                while b"\n" not in buf:
                    left = None if deadline is None else deadline - time.monotonic()
                    if left is not None and left <= 0:
                        return
                    s.settimeout(45 if left is None else min(45, left))   # grovyd pings every 15s
                    try:
                        chunk = s.recv(1 << 16)
                    except socket.timeout:
                        if deadline is not None and time.monotonic() >= deadline:
                            return
                        raise CommandError("unavailable", "grovyd stopped answering")
                    except OSError as e:
                        raise CommandError("unavailable", f"lost grovyd ({e.strerror or e})")
                    if not chunk:
                        return
                    buf += chunk
                line, buf = buf.split(b"\n", 1)
                m = json.loads(line)
                if m.get("ping"):
                    continue
                if m.get("end"):
                    return
                if set(m) == {"error"}:   # refused: nothing to watch
                    e = m["error"]
                    raise CommandError(e.get("code") or "failed", e.get("message") or "", e.get("data"))
                yield m
        finally:
            s.close()
    return lines()


def _stream_id(h):
    """A stream's id from a handle ({"$stream": id}), stream.new's result, or the id itself."""
    if isinstance(h, dict):
        h = h.get("$stream") or h.get("id")
    if not isinstance(h, str):
        raise TypeError("a stream: its id, or a {\"$stream\": id} handle")
    return h


class Writer:
    """An open stream's write side (stream_open): write(), then close() or fail(why). `.stream` is the handle to
    pass on ({"$stream": id}); `.writer` is the capability to write, keep it to yourself."""

    CHUNK = 1 << 20

    def __init__(self, res):
        self.id, self.writer, self.stream = res["id"], res["writer"], res["stream"]
        self.size = res.get("size", 0)

    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8", "surrogateescape")
        import base64
        for i in range(0, len(data), self.CHUNK):
            got = call("stream.send", {"writer": self.writer, "at": self.size,
                                       "data": base64.b64encode(data[i:i + self.CHUNK]).decode()})
            self.size = got["size"]
        return len(data)

    def close(self):
        return call("stream.finish", {"writer": self.writer})

    def fail(self, error):
        return call("stream.finish", {"writer": self.writer, "error": str(error) or "failed"})

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        if et is None:
            self.close()
        else:
            self.fail(f"{et.__name__}: {ev}")


def stream_open(name=None, *, type=None, ttl=None):
    """A new open stream: returns its Writer (`w.write(b)`, `w.close()`; or `with grovy.stream_open() as w:`)."""
    args = {"open": True, **({"name": name} if name else {}), **({"type": type} if type else {}),
            **({"ttl": ttl} if ttl else {})}
    return Writer(call("stream.new", args))


def stream_new(data=None, *, path=None, name=None, type=None, ttl=None):
    """A stream from `data` (bytes or text), or `path` (a file served from disk as it is now: its original bytes or
    nothing). Returns stream.new's result: `id`, `stream` (the handle to pass on), `writer` (removes it), size."""
    if path is not None:
        return call("stream.new", {"path": os.path.abspath(path), **({"name": name} if name else {}),
                                   **({"type": type} if type else {}), **({"ttl": ttl} if ttl else {})})
    w = stream_open(name, type=type, ttl=ttl)
    w.write(data or b"")
    res = w.close()
    return dict(res, id=w.id, stream=w.stream, writer=w.writer)


def read(h, start=0, *, follow=False, timeout=30.0):
    """A stream's bytes from offset `start`, in chunks: `for chunk in grovy.read(h): ...`. `follow`: keep reading an
    open stream until it is closed. Raises CommandError: gone (its data.earliest says where it starts now), conflict
    (a file stream whose file changed), and failed when the stream itself failed (after what it holds)."""
    import base64
    sid, off = _stream_id(h), start
    while True:
        got = call("stream.get", {"stream": sid, "from": off, "wait": 25 if follow else 0},
                   timeout=timeout + (25 if follow else 0))
        data = base64.b64decode(got["data"])
        if data:
            yield data
        off = got["next"]
        if got["state"] == "failed" and off >= got["size"]:
            e = got.get("error") or {}
            raise CommandError(e.get("code") or "failed", e.get("message") or "the stream failed")
        if got["eof"] or (not follow and off >= got["size"]):
            return
