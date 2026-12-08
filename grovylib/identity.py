"""Who is on the other end of grovyd's shared Unix socket (DESIGN.md, "Commands" → identity).

A session's own socket says who it is by itself. The shared socket is never the user: a process started from inside
a session can easily end up outside every pane with a clean environment (`tmux new -d`, `systemd-run --user`, cron),
so "outside every pane" proves nothing. There the caller's process (SO_PEERCRED) is looked up among the processes
of this daemon's tmux panes: inside a session's pane it is that session; otherwise an unidentified local caller
("local"), with a session's permissive defaults and nothing user-only. The user is the phone (the login cookie).
"""
import os
import socket
import struct
import threading
import time

from . import core, registry, tmuxctl

CACHE = 2.0   # seconds a pane list answers "this process is in session X"; "not in any" asks tmux again


class Panes:
    """{pane pid: session name}, cached briefly. Only a match may come from the cache: deciding a caller is outside
    every pane always takes a fresh list, so a pane that just started can't be missed."""

    def __init__(self, state, list_panes=None):
        self.state = state
        self.list_panes = list_panes or (lambda: tmuxctl.pane_owners(state))
        self.lock = threading.Lock()
        self.at, self.map = 0.0, {}

    def get(self, fresh):
        with self.lock:
            if not fresh and time.monotonic() - self.at < CACHE:
                return self.map
        m = self.list_panes()   # raises when tmux can't answer
        with self.lock:
            self.at, self.map = time.monotonic(), dict(m)
        return m


def peer(conn):
    """(pid, uid) of the process at the other end of a Unix socket, or None."""
    try:
        pid, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        return pid, uid
    except (OSError, AttributeError, struct.error):
        return None


def ancestors(pid, limit=64):
    """pid and its parents up to init, from /proc. Raises OSError when /proc can't tell."""
    out = []
    while pid > 1 and len(out) < limit:
        out.append(pid)
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read()
        pid = int(stat[stat.rindex(b")") + 2:].split()[1])
    return out


def main_socket_caller(conn, store, claimed=None, cwd=None):
    """The Caller for a connection on the shared socket: "session" (found by its process) or "local", never the
    user. `claimed` (GROVY_SESSION in the request) only says what `self` means for a local caller, for convenience;
    grants never read it."""
    def local(why):
        return registry.Caller("local", None, cwd, claimed=claimed, via="socket", note=why)
    p = peer(conn)
    if p is None:
        return local("the socket didn't say which process is calling")
    pid, uid = p
    if uid != os.getuid():
        return local("another user's process")
    try:
        chain = ancestors(pid)
    except (OSError, ValueError, IndexError):
        return local("its process can't be looked up")
    panes = getattr(store, "panes", None)
    if panes is None:
        return local("no pane list")
    try:
        for fresh in (False, True):
            m = panes.get(fresh)
            hit = next((m[x] for x in chain if x in m), None)
            if hit:
                return registry.Caller("session", store._canon(hit), cwd, via="socket")
    except Exception as e:   # tmux can't answer
        return local(f"tmux can't say ({e})")
    return local("not inside any session's pane")
