"""Asks: a command call a grant marked `ask`, held until the user decides on the phone (docs/commands.md, "Authority").

The answer covers that one call only, is checked against the grants again before the call runs (registry._clear),
and never outlives the daemon: asks live in memory only, and the ones still waiting are refused when grovyd stops.
The caller waits as long as it said it would (its own timeout, at most PERMISSION_TIMEOUT); a caller that hangs up
takes its ask with it.
"""
import collections
import json
import select
import socket
import threading
import uuid

from . import core, fns

KEEP = 3600   # seconds a decided ask stays listed (as decided), for the phone to see what became of it
KEEP_PER_CALLER = 20   # decided asks kept per caller (a caller hanging up at once can't fill the table)...
KEEP_MAX = 500         # ...and in all
DECIDED_ARGS = 200     # characters of each argument a decided ask keeps (a waiting one: core.clip's)
MAX_PENDING = 5      # asks waiting at once per caller; more are refused, without bothering the phone
NOTIFY_GAP = 30      # seconds between push notifications for one caller's asks (the sheet still shows each)


def _fn_text(s, v, depth=0):
    """`v` (call arguments, validated) with each function argument (an fn schema: compiled to core by now) as twig
    source text, which is what a person can read and judge; everything else as it is."""
    if depth > 16 or not isinstance(s, dict):
        return v
    if "fn" in s and isinstance(v, list):
        return fns.text(v)
    props = s.get("properties")
    if isinstance(v, dict) and isinstance(props, dict):
        return {k: _fn_text(props.get(k), x, depth + 1) for k, x in v.items()}
    return v


def _public(a):
    return {k: v for k, v in a.items() if not k.startswith("_")}


class Asks:
    def ask_open(self, caller, name, args, resources, why="", versions=None, note=None):
        """Hold one call for the user's decision. Returns the ask (pass it to ask_wait), or None when this caller
        already has MAX_PENDING waiting."""
        wait = caller.wait if isinstance(caller.wait, (int, float)) and caller.wait > 0 else 30.0
        wait = min(float(wait), float(core.PERMISSION_TIMEOUT))
        try:
            shown = json.loads(json.dumps(args))
        except (TypeError, ValueError):
            shown = {}
        cmd = self.registry.get(name) if getattr(self, "registry", None) is not None else None
        fn_keys = []
        if cmd is not None:   # (before clip, which would cut a core's lists into something that isn't one)
            props = cmd.args.get("properties") if isinstance(cmd.args, dict) else None
            fn_keys = [k for k, x in shown.items() if isinstance(props, dict) and isinstance(props.get(k), dict)
                       and "fn" in props[k] and isinstance(x, list)] if isinstance(shown, dict) else []
            shown = _fn_text(cmd.args, shown)
        a = {"id": uuid.uuid4().hex, "session": caller.session, "who": caller.describe(), "command": name,
             "args": core.clip(shown),
             # the arguments shown as twig text (several lines, meant so): any other text is shown quoted, so a line
             # break in it can't fake another argument's line on the card
             "fns": fn_keys, "resources": [[t, v] for t, v in resources], "why": str(why)[:500],
             "created": core.now(), "expires": core.now() + wait, "status": "pending",
             # the versions of what it names, as shown: the OK covers these only (registry._clear)
             "versions": dict(versions or {}), "note": note,
             "_ev": threading.Event(), "_conn": caller.conn,
             # whose bucket (cap, pushes): the identified principal, never what a local caller claims to be
             "_key": (caller.principal, caller.session)}
        with self.lock:
            self._ask_prune()   # (the table holds at most KEEP_MAX decided asks: counting below stays cheap)
            if sum(x["status"] == "pending" and x["_key"] == a["_key"] for x in self.grant_asks.values()) >= MAX_PENDING:
                return None
            self.grant_asks[a["id"]] = a
            push = core.now() - self.ask_pushed.get(a["_key"], 0) >= NOTIFY_GAP
            if push:
                self.ask_pushed[a["_key"]] = core.now()
        self.objects.invalidate("ask")   # (ask.list's watchers)
        self.publish(caller.session, ask=a["id"])
        if push:
            target = ", ".join(str(v) for _, v in resources)
            self._notify(caller.session or "", "input",   # "": a caller outside any session (no session's link)
                         f"{a['who']} asks to run {name}" + (f" ({target})" if target else ""))
        return a

    def ask_wait(self, a):
        """Block until the user answers, the wait is over, or the caller hangs up. "allow", "deny", "timeout",
        "gone" or "restart"."""
        conn = a.get("_conn")
        while not a["_ev"].wait(0.25):
            if core.now() > a["expires"]:
                self._ask_end(a, "timeout")
                break
            if conn is not None and _hung_up(conn):
                self._ask_end(a, "gone")
                break
        with self.lock:
            return {"allowed": "allow", "denied": "deny"}.get(a["status"], a["status"])

    def _ask_end(self, a, status):
        with self.lock:
            if a["status"] != "pending":
                return
            self._ask_decided(a, status)
        self.objects.invalidate("ask")
        self.publish(a["session"], ask=a["id"])

    def ask_answer(self, aid, decision):
        """The user's decision on one ask. First answer wins."""
        if decision not in ("allow", "deny"):
            return 400, "decision: allow or deny"
        with self.lock:
            a = self.grant_asks.get(aid)
            if a is None:
                return 404, "no such request (it may have ended: grovyd restarted, or the caller gave up)"
            if a["status"] != "pending":
                return 409, f"already {a['status']}"
            if core.now() > a["expires"]:
                return 409, "too late: the caller stopped waiting"
            self._ask_decided(a, "allowed" if decision == "allow" else "denied")
        self.objects.invalidate("ask")
        self.publish(a["session"], ask=aid)
        return 200, a["status"]

    def asks(self, pending_only=True):
        with self.lock:
            return [_public(a) for a in sorted(self.grant_asks.values(), key=lambda x: x["created"])
                    if not pending_only or a["status"] == "pending"]

    def refuse_asks(self, status="restart"):
        """grovyd is stopping: every ask still waiting is refused (consent never survives a restart)."""
        with self.lock:
            open_ = [a for a in self.grant_asks.values() if a["status"] == "pending"]
            for a in open_:
                self._ask_decided(a, status)
        if open_:
            self.objects.invalidate("ask")
        for a in open_:
            self.publish(a["session"], ask=a["id"])

    def _ask_decided(self, a, status):
        """Under self.lock: ask `a` is decided. It stays listed a while (KEEP), with less of its arguments, among at
        most KEEP_PER_CALLER of its caller's and KEEP_MAX in all."""
        a["status"], a["decided"] = status, core.now()
        a["_ev"].set()
        a["args"], a["_conn"] = core.clip(a["args"], DECIDED_ARGS), None
        self.ask_done.append(a["id"])
        mine = self.ask_done_by.setdefault(a["_key"], collections.deque())
        mine.append(a["id"])
        while len(mine) > KEEP_PER_CALLER:
            self.grant_asks.pop(mine.popleft(), None)
        self._ask_prune()

    def _ask_prune(self):
        """Under self.lock: forget decided asks past KEEP, or beyond KEEP_MAX, oldest first."""
        done, by = self.ask_done, self.ask_done_by
        while done:
            a = self.grant_asks.get(done[0])
            if a is not None and len(done) <= KEEP_MAX and core.now() - a["decided"] <= KEEP:
                break
            aid = done.popleft()
            if a is None:   # (already dropped: its caller's own cap)
                continue
            del self.grant_asks[aid]
            mine = by.get(a["_key"])
            if mine and mine[0] == aid:
                mine.popleft()
            if not mine:
                by.pop(a["_key"], None)


def _hung_up(conn):
    try:
        r, _, _ = select.select([conn], [], [], 0)
        if not r:
            return False
        return conn.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
    except BlockingIOError:
        return False
    except (OSError, ValueError):
        return True
