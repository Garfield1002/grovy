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
compared by device and inode with the roots, so a bind mount of one elsewhere is seen too. Their paths as configured
and every symlink on the way to them count as well (dotfiles: ~/.config/grovy a link elsewhere): a grovy:entry that is
such a link, or a folder above one, is refused, since renaming or removing it moves grovy's settings away (grants.json
gone = the built-in defaults). A hard link to a file in them made elsewhere can't be told apart from any other file (a
limitation, docs/DESIGN.md).

Plugins reading or writing files themselves (a file in a session's folder: git.file.get, doc.*) ask `protected(path)`
(grovy.protected) and refuse such a path to every caller but the user.

Cheap and import-light: core only (the hook loads registry's importers, not this).
"""
import os

from . import core

LABELS = {"config": "grovy's settings", "state": "grovy's state", "socket": "grovy's sockets"}
LINKS_MAX = 40   # symlinks followed while finding the ones on the way to a root (a loop ends there)


def _given():
    """[(absolute path as configured, label)]: the folders before any symlink in them is resolved."""
    out = [(core.config_dir(), LABELS["config"]), (core.env("STATE_DIR") or core.default_state_dir(), LABELS["state"]),
           (core.default_state_dir(), LABELS["state"])]
    try:
        out += [(core.session_sock_dir(), LABELS["socket"]), (core.sock_path(), LABELS["socket"])]
    except OSError:
        pass
    return [(os.path.abspath(p), label) for p, label in out if p]


def _links(path, out, budget):
    """Add to `out` every symlink met on the way to `path` (absolute, lexical), its targets' own included: renaming or
    removing any of them moves or drops what `path` names. budget: [symlinks left to follow]."""
    parts = [x for x in path.split("/") if x]
    cur = "/"
    for i, part in enumerate(parts):
        nxt = os.path.join(cur, part)
        if budget[0] > 0 and os.path.islink(nxt):
            out.add(nxt)
            budget[0] -= 1
            try:
                target = os.readlink(nxt)
            except OSError:
                return
            rest = "/".join(parts[i + 1:])
            _links(os.path.normpath(os.path.join(cur, target, rest)), out, budget)
            return
        cur = nxt


def roots():
    """[(path, label)] of grovy's own folders (and sockets), existing or not: first their canonical paths (outermost
    only), then the paths as configured and every symlink on the way to them (dotfiles: ~/.config/grovy -> elsewhere),
    which a grovy:entry or grovy:tree is compared with too (renaming the link moves grovy's settings away)."""
    out = []

    def add(p, label):
        if p and all(p != q for q, _ in out):
            out.append((p, label))
    given = _given()
    for p, label in given:
        add(os.path.realpath(p), label)
    # (a root inside another one adds nothing: drop it, so each answer names the outermost)
    out = [(p, label) for p, label in out if not any(p != q and p.startswith(q.rstrip("/") + "/") for q, _ in out)]
    for p, label in given:
        found = set()
        _links(p, found, [LINKS_MAX])
        for q in [p] + sorted(found):
            add(q, label)
    return out


def ids(rs=None):
    """{(device, inode): (path, label)} of the roots that exist, followed and not (a link itself): a bind mount of one
    elsewhere, or the same name in another case on a case-insensitive filesystem, is the same folder."""
    out = {}
    for p, label in roots() if rs is None else rs:
        for look in (os.stat, os.lstat):
            try:
                st = look(p)
            except OSError:
                continue
            out.setdefault((st.st_dev, st.st_ino), (p, label))
    return out


def _above(rs):
    """({path: (root, label)}, {(device, inode): (root, label)}) of every folder above one of the roots `rs` (the
    configured path's and the canonical one's): a folder that holds grovy's own."""
    names, known = {}, {}
    for root, label in rs:
        p = root
        while p != "/":
            p = os.path.dirname(p)
            names.setdefault(p, (root, label))
    for p, hit in names.items():
        try:
            st = os.stat(p)
        except OSError:
            continue
        known.setdefault((st.st_dev, st.st_ino), hit)
    return names, known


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


def holds(path, entry=False):
    """(root, label) when canonical folder `path` holds one of grovy's own folders (or a symlink on the way to one)
    below it, else None: by name, and by device and inode (a bind mount, another case of the same name). entry: `path`
    itself is looked at as given (lstat)."""
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    rs = roots()
    for root, label in rs:
        if root != path and _under(root, path):
            return root, label
    names, known = _above(rs)
    if path in names:
        return names[path]
    try:
        st = os.lstat(path) if entry else os.stat(path)
    except OSError:
        return None
    return known.get((st.st_dev, st.st_ino))


def why(path, tree=False, entry=False):
    """The refusal for a caller other than the user acting on `path` (tree: a folder and everything below it; entry:
    the name itself, which a rename or remove moves or drops with all below it), or None when it isn't grovy's own."""
    hit = inside(path, entry)
    if hit is not None:
        return (f"{path} is in {hit[1]} ({hit[0]}): grovy's own files (grants, plugins, the login token...) can only "
                "be read or changed by you, not through a command")
    if tree or entry:
        hit = holds(path, entry)
        if hit is not None:
            return (f"{path} holds {hit[1]} ({hit[0]}): grovy's own files can only be read or changed by you, so a "
                    "folder above them (or a link to them) can't be copied, served, moved or removed by anyone else")
    return None


def protected(path):
    """What a plugin asks about a file it reads or writes itself (grovy.protected): the refusal when the canonical
    `path` is in grovy's own folders, else None. A plugin refuses such a path to every caller but the user."""
    if not isinstance(path, str) or not os.path.isabs(path):
        return None
    return why(os.path.realpath(path))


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
