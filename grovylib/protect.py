"""grovy's own folders: what no caller but the user may read or change through a command (docs/DESIGN.md, "Files
and the twig shell", "grovy's own folders").

They hold what makes grovy's authority: the config folder (grants.json, peers.json with the peers' tokens, plugins/
that grovyd runs, custom.js/css, themes, instructions.md), the state folder (the login token, sessions.json, the
jobs, streams, TLS keys, push keys, every plugin's data), the default state folder (the peers' sockets live there),
and the daemon's sockets when they are outside the state folder ($XDG_RUNTIME_DIR). Writing grants.json is
grant.set, dropping a file in plugins/ is plugin.enable, reading the token is login.get: all of them the user's alone.

Registry.decide refuses, for every caller but the user (a rule the user made included, as for grants.NEVER), a
grovy:path or grovy:entry resource in or under one of them, and a grovy:tree resource (a folder and all below it)
that is in one or holds one. Paths are canonical before grants see them; besides the path, each folder on the way is
compared by device and inode with the roots, so a bind mount of one elsewhere is seen too. A hard link to a file in
them made elsewhere can't be told apart from any other file (a limitation, docs/DESIGN.md).

Cheap and import-light: core only (the hook loads registry's importers, not this).
"""
import os

from . import core

LABELS = {"config": "grovy's settings", "state": "grovy's state", "socket": "grovy's sockets"}


def roots():
    """[(canonical path, label)] of grovy's own folders (and sockets): the ones that exist or not alike."""
    out = []

    def add(p, label):
        if p:
            p = os.path.realpath(p)
            if all(p != q for q, _ in out):
                out.append((p, label))
    add(core.config_dir(), LABELS["config"])
    add(core.env("STATE_DIR") or core.default_state_dir(), LABELS["state"])
    add(core.default_state_dir(), LABELS["state"])
    try:
        add(core.session_sock_dir(), LABELS["socket"])
        add(core.sock_path(), LABELS["socket"])
    except OSError:
        pass
    # (a root inside another one adds nothing: drop it, so each answer names the outermost)
    return [(p, label) for p, label in out if not any(p != q and p.startswith(q.rstrip("/") + "/") for q, _ in out)]


def ids(rs=None):
    """{(device, inode): (path, label)} of the roots that exist: a bind mount of one elsewhere is the same folder."""
    out = {}
    for p, label in roots() if rs is None else rs:
        try:
            st = os.stat(p)
        except OSError:
            continue
        out[(st.st_dev, st.st_ino)] = (p, label)
    return out


def _under(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def inside(path, entry=False):
    """(root, label) when canonical `path` is one of grovy's own folders or in one, else None. entry: the last part
    is kept as given (grovy:entry): it is looked at itself (lstat), never followed."""
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    rs = roots()
    for root, label in rs:
        if _under(path, root):
            return root, label
    known = ids(rs)
    if not known:
        return None
    p, first = path, True
    while True:
        try:
            st = os.lstat(p) if (entry and first) else os.stat(p)
            hit = known.get((st.st_dev, st.st_ino))
            if hit is not None:
                return hit
        except OSError:
            pass
        if p == "/":
            return None
        p, first = os.path.dirname(p), False


def holds(path):
    """(root, label) when canonical folder `path` holds one of grovy's own folders (below it), else None."""
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    for root, label in roots():
        if root != path and _under(root, path):
            return root, label
    return None


def why(path, tree=False, entry=False):
    """The refusal for a caller other than the user acting on `path` (tree: a folder and everything below it), or
    None when it isn't grovy's own."""
    hit = inside(path, entry)
    if hit is not None:
        return (f"{path} is in {hit[1]} ({hit[0]}): grovy's own files (grants, plugins, the login token...) can only "
                "be read or changed by you, not through a command")
    if tree:
        hit = holds(path)
        if hit is not None:
            return (f"{path} holds {hit[1]} ({hit[0]}): grovy's own files can only be read or changed by you, so a "
                    "folder above them can't be copied, served or moved as a whole by anyone else")
    return None


PATH_TYPES = {"grovy:path": False, "grovy:entry": True}
TREE = "grovy:tree"


def refuse(resources):
    """The first refusal among a call's resources [(domain type, canonical value)], or None."""
    for ref, value in resources:
        if ref in PATH_TYPES:
            w = why(value, entry=PATH_TYPES[ref])
        elif ref == TREE:
            w = why(value, tree=True)
        else:
            continue
        if w:
            return w
    return None
