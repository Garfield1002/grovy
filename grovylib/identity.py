"""Who is on the other end of grovyd's shared Unix socket (DESIGN.md, "Commands" → identity).

A session's own socket says who it is by itself. The shared socket is for your terminal and for sessions started
before sessions had sockets: there the caller's process (SO_PEERCRED) is looked up among the processes of this
daemon's tmux panes. Inside a session's pane: that session. Outside every pane: the user, unless its environment
says it was started inside a session of this daemon (a background job a session left behind): then an unidentified
local caller, never the user. Anything that can't be checked is never the user.
"""
import os
import socket
import struct
import threading
import time

from . import core, registry, tmuxctl

CACHE = 2.0   # seconds a pane list answers "this process is in session X"; "not in any" always asks tmux again


class Panes:
    """{pane pid: session name}, cached briefly. Only a match may come from the cache: deciding a caller is outside
    every pane (the user) always takes a fresh list, so a pane that just started can't be missed."""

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


def started_in_session(pid, state):
    """Whether the process was started with a grovy session's environment for this state dir."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            env = dict(x.split(b"=", 1) for x in f.read().split(b"\0") if b"=" in x)
    except OSError:
        return True   # can't tell: never the user
    name = (env.get(b"GROVY_SESSION") or env.get(b"CCS_SESSION") or b"").decode(errors="replace")
    sd = (env.get(b"GROVY_STATE_DIR") or env.get(b"CCS_STATE_DIR") or b"").decode(errors="replace")
    return core.valid_name(name) and bool(sd) and os.path.realpath(sd) == os.path.realpath(state)


def main_socket_caller(conn, store, claimed=None, cwd=None):
    """The Caller for a connection on the shared socket. `claimed` (GROVY_SESSION in the request) only says what
    `self` means for a caller this can't identify; it is never who the caller is."""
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
    except Exception as e:   # tmux can't answer: can't tell, so not the user
        return local(f"tmux can't say ({e})")
    if started_in_session(pid, store.dir):
        return local("started inside a grovy session")
    return registry.Caller("user", None, cwd, via="socket")
