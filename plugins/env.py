"""grovy's built-in env plugin: the environment programs run in on the machine it runs on (docs/DESIGN.md,
"Environment and programs"): who and where grovyd runs, its PATH, its variables, and which program a name runs.
Read commands only. Another machine's: `--machine pc` (its own grovyd's), forwarded like any command.

Commands:
    env.get                     {host, user, uid, gid, home, shell, os {system, release, version, machine}, path
                                [{dir, exists, refused?}], time {now, zone, utc_offset}}: uname/whoami/hostname/date
    env.var.list {where?}       grovyd's variables: [{name, value, hidden}]
    env.var.get {name}          one: {name, value, hidden} (not_found if unset)
    env.program.get {name}      which: {name, path, canonical, matches [{path, canonical}]} (not_found if none)
    env.program.list {where?, sort_by?}   every program on PATH, the one a name runs: [{name, path}]

All of it is grovyd's own environment (the service's), not a terminal's or a session's: it is what grovy runs
programs and hooks with. A REPL's `$PATH` is its terminal's.

Variable values may be secrets (API keys, tokens). Only you (the phone) see every value. Anyone else (a session, a
program on this computer, a rule, another machine's caller) sees every name, and the value only of the names in
PLAIN (PATH, HOME, LANG, ...): the others are `hidden: true` with value null. A program on this computer running as
you can read grovyd's /proc/PID/environ itself; grovy is never the channel that hands secrets to a session (one in
a container could not read it) or to another machine. Grants can deny these commands, never widen what is shown.
Not a boundary against a caller that may run programs (exec.new: `printenv`): that one has your full power.
"""
import os
import re
import stat
import time

# Variables whose values everyone sees: never secrets by convention (locations, locale, terminal, editor).
PLAIN = frozenset({"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ", "TERM", "COLORTERM", "PWD",
                   "TMPDIR", "EDITOR", "VISUAL", "PAGER", "HOSTNAME", "MANPATH", "INFOPATH", "XDG_RUNTIME_DIR",
                   "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_DIRS",
                   "XDG_DATA_DIRS", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "DISPLAY", "WAYLAND_DISPLAY",
                   "SHLVL", "PYTHONPATH", "GOPATH", "CARGO_HOME", "JAVA_HOME", "NODE_PATH", "VIRTUAL_ENV", "CONDA_PREFIX",
                   "DESKTOP_SESSION", "INVOCATION_ID", "JOURNAL_STREAM", "MAIL", "MOTD_SHOWN", "OLDPWD", "UID"})
PLAIN_PREFIX = ("LC_",)
PROGRAMS_MAX = 20000   # programs env.program.list gives at most
NAME_RE = re.compile(r"[^/\0]{1,255}")


def plain(name):
    return name in PLAIN or name.startswith(PLAIN_PREFIX)


def path_dirs():
    """grovyd's PATH, in order: [(entry as written, its absolute form or None)]. An empty or relative entry means a
    folder relative to grovyd's own working directory (never what a caller means by it): kept, never searched."""
    out = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        out.append((d, d if d.startswith("/") else None))
    return out


def executable(p):
    try:
        st = os.stat(p)   # (a link to a program is that program: which follows it)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and os.access(p, os.X_OK)


def setup(grovy):
    def refused(call, d):
        """Why folder d isn't looked into for this caller (grovy's own folders: only you), else None."""
        if call.caller.is_user:
            return None
        return grovy.protected(os.path.realpath(d), tree=True)

    def var(call, name):
        v = os.environ.get(name)
        show = call.caller.is_user or plain(name)
        return {"name": name, "value": v if show else None, "hidden": not show}

    def get(call):
        import platform
        import pwd
        import socket
        u = os.uname()
        try:
            pw = pwd.getpwuid(os.getuid())
            user, home, shell = pw.pw_name, pw.pw_dir, pw.pw_shell
        except KeyError:
            user, home, shell = None, os.environ.get("HOME"), os.environ.get("SHELL")
        path = []
        for d, absolute in path_dirs():
            e = {"dir": d, "exists": bool(absolute) and os.path.isdir(absolute)}
            if absolute is None:
                e["refused"] = "not absolute: relative to grovyd's own folder, never searched"
            else:
                why = refused(call, absolute)
                if why:
                    e["refused"] = why
            path.append(e)
        now = time.time()
        lt = time.localtime(now)
        return {"host": socket.gethostname(), "user": user, "uid": os.getuid(), "gid": os.getgid(), "home": home,
                "shell": shell or None,
                "os": {"system": u.sysname, "release": u.release, "version": u.version, "machine": u.machine,
                       "distro": _distro()},
                "python": platform.python_version(), "path": path,
                "time": {"now": round(now, 3), "zone": lt.tm_zone, "utc_offset": lt.tm_gmtoff}}

    TIME = {"type": "object", "properties": {
        "now": {"type": "number", "format": "time", "description": "this machine's clock, seconds since 1970"},
        "zone": {"type": "string"}, "utc_offset": {"type": "integer", "description": "seconds east of UTC"}}}
    grovy.define("get", get, {"type": "object", "additionalProperties": False, "properties": {}},
                 read=True, depends=["env"], volatile=["time"], returns={
                     "type": "object", "required": ["host", "user", "uid", "home", "shell", "os", "path", "time"],
                     "properties": {"host": {"type": "string"}, "user": {"type": ["string", "null"]},
                                    "uid": {"type": "integer"}, "gid": {"type": "integer"},
                                    "home": {"type": ["string", "null"]}, "shell": {"type": ["string", "null"]},
                                    "os": {"type": "object"}, "python": {"type": "string"},
                                    "path": {"type": "array", "items": {"type": "object"}}, "time": TIME}},
                 doc="Who and where grovyd runs: host name, user, home, login shell, the OS (uname, distribution), "
                     "its PATH folders (in order: those that exist), and the clock and time zone.")

    VAR = {"type": "object", "required": ["name", "value", "hidden"], "properties": {
        "name": {"type": "string"},
        "value": {"type": ["string", "null"], "description": "null when hidden"},
        "hidden": {"type": "boolean", "description": "the value may be a secret: only you see it"}}}

    def var_list(call):
        items = [var(call, n) for n in sorted(os.environ)]
        return grovy.where(call, items, label=lambda x: x["name"])
    grovy.define("var.list", var_list, {"type": "object", "additionalProperties": False, "properties": {
                     "where": grovy.fn(VAR, "only those for which this twig gives true, e.g. "
                                            "'_.name.starts_with(\"XDG_\")'"),
                     "sort_by": grovy.fn(VAR, "order by this twig's value")}},
                 read=True, depends=["env"], columns=["name", "value"], returns={"type": "array", "items": VAR},
                 doc="grovyd's environment variables. Values that may be secrets show only to you (hidden: true "
                     "for anyone else); PATH, HOME, LANG and the like show to all.")

    def var_get(call):
        n = call.args["name"]
        if n not in os.environ:
            raise grovy.Error("not_found", f"{n} isn't set in grovyd's environment")
        return var(call, n)
    grovy.define("var.get", var_get, {"type": "object", "required": ["name"], "additionalProperties": False,
                                      "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 1024}}},
                 read=True, depends=["env"], positional=["name"], returns=VAR,
                 doc="One of grovyd's environment variables (its value only to you, unless it is a plain one such "
                     "as PATH).")

    PROGRAM = {"type": "object", "required": ["name", "path", "canonical", "matches"], "properties": {
        "name": {"type": "string"},
        "path": {"type": "string", "description": "what the name runs: the first match on PATH"},
        "canonical": {"type": "string", "description": "that, links resolved"},
        "matches": {"type": "array", "description": "every match on PATH, in order (the first runs)",
                    "items": {"type": "object", "properties": {"path": {"type": "string"},
                                                               "canonical": {"type": "string"}}}}}}

    def program_get(call):
        n = call.args["name"]
        if not NAME_RE.fullmatch(n) or n in (".", ".."):
            raise grovy.Error("invalid", f"{n!r}: a program's name, without a /")
        matches = []
        for _, d in path_dirs():
            if d is None or refused(call, d):
                continue
            p = os.path.join(d, n)
            if executable(p) and all(m["path"] != p for m in matches):
                matches.append({"path": p, "canonical": os.path.realpath(p)})
        if not matches:
            raise grovy.Error("not_found", f"{n}: not found on grovyd's PATH (env get lists its folders)")
        return {"name": n, "path": matches[0]["path"], "canonical": matches[0]["canonical"], "matches": matches}
    grovy.define("program.get", program_get, {"type": "object", "required": ["name"], "additionalProperties": False,
                                              "properties": {"name": {"type": "string", "maxLength": 255,
                                                                      "description": "a program's name, e.g. git"}}},
                 read=True, depends=["env"], positional=["name"], returns=PROGRAM,
                 doc="Which program a name runs (like which -a): the first match on grovyd's PATH, its canonical "
                     "path, and every match in order.")

    ITEM = {"type": "object", "required": ["name", "path"], "properties": {
        "name": {"type": "string"}, "path": {"type": "string"}}}

    def program_list(call):
        seen, out = set(), []
        for _, d in path_dirs():
            if d is None or refused(call, d):
                continue
            try:
                names = sorted(os.listdir(d))
            except OSError:
                continue
            for n in names:
                if n in seen:
                    continue
                p = os.path.join(d, n)
                if executable(p):
                    seen.add(n)
                    out.append({"name": n, "path": p})
                    if len(out) > PROGRAMS_MAX:
                        raise grovy.Error("failed", f"more than {PROGRAMS_MAX} programs on PATH")
        out.sort(key=lambda x: x["name"])
        return grovy.where(call, out, label=lambda x: x["name"])
    grovy.define("program.list", program_list, {"type": "object", "additionalProperties": False, "properties": {
                     "where": grovy.fn(ITEM, "only those for which this twig gives true, e.g. "
                                             "'_.name.starts_with(\"git\")'"),
                     "sort_by": grovy.fn(ITEM, "order by this twig's value")}},
                 read=True, depends=["env"], columns=["name", "path"], returns={"type": "array", "items": ITEM},
                 doc="Every program on grovyd's PATH, by name, with the one each name runs (the first match).")


def _distro():
    """The distribution's name (/etc/os-release PRETTY_NAME), or None where there is none (macOS)."""
    for p in ("/etc/os-release", "/usr/lib/os-release"):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("PRETTY_NAME="):
                        return line.split("=", 1)[1].strip().strip('"\'') or None
        except OSError:
            continue
    return None
