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

    EXIT = {"invalid": 2, "not_found": 3, "denied": 4, "conflict": 5, "unavailable": 6, "failed": 1}

    def __init__(self, code, message, data=None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.data = code, message, data

    @property
    def exit_code(self):
        return self.EXIT.get(self.code, 1)


TIMEOUT_MAX = 7 * 24 * 3600


def check_timeout(t):
    """A wait the caller picked: a finite number of seconds, more than 0 (a week at most)."""
    import math
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or not 0 < t <= TIMEOUT_MAX:
        raise CommandError("invalid", f"timeout: a number of seconds, more than 0 and at most {TIMEOUT_MAX}, not {t!r}")
    return float(t)


def _session():
    s = os.environ.get("GROVY_SESSION") or os.environ.get("CCS_SESSION")
    return s or None


def request(msg, timeout=30.0):
    msg = dict(msg, type="cmd", session=_session(), timeout=timeout)
    try:
        msg["cwd"] = os.getcwd()
    except OSError:
        pass
    try:
        reply = client.sock_request(msg, timeout=timeout)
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


def call(name, args=None, /, *, timeout=30.0, **kwargs):
    """Run one of grovy's commands and return its result: `grovy.call("session.list")`,
    `grovy.call("session.rename", session="t1", name="t2")` (the command's own `name`, not this one's: the first two
    parameters are positional only), or the arguments as a dict: `grovy.call("x.set", {"timeout": 5})` for an argument
    named like an option here. Raises CommandError. `timeout` (seconds) is yours to pick: how long to wait."""
    if args is not None and not isinstance(args, dict):
        raise TypeError("args: a dict of named arguments")
    args = dict(args or {}, **kwargs)
    reply = request({"name": name, "args": args}, timeout=check_timeout(timeout))
    err = reply.get("error")
    if isinstance(err, dict):
        raise CommandError(err.get("code") or "failed", err.get("message") or "", err.get("data"))
    if "result" not in reply:
        raise CommandError("failed", "grovyd's answer had no result")
    return reply["result"]


def complete(type_name, prefix="", timeout=2.0):
    """Candidates for a domain type (`grovy:session`), for tab completion. [] when grovyd isn't there."""
    try:
        got = request({"complete": type_name, "prefix": prefix}, timeout=timeout).get("result")
    except CommandError:
        return []
    return got if isinstance(got, list) else []
