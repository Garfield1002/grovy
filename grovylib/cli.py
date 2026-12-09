"""The `grovy` command line."""
import argparse
import json
import os
import re
import shutil
import sys
import threading
import time

from . import cleanup, client, cmdcli, completion, core, hook, install, mcp, projects, remote, scriptlib, sessions, setupflow, tmuxctl, tui, update


# The STATE column on a terminal: what it means for you, at a glance. Ready (green), busy (cyan), wants you (bold
# yellow), broken (bold red), nothing known or nothing running (dim). Anything else, e.g. from a newer grovy on
# another machine, is shown plain.
STATE_LOOK = {"idle": ("●", "green"), "working": ("●", "cyan"), "starting": ("◌", "cyan"),
              "needs_input": ("▲", "yellow", "bold"), "error": ("✗", "red", "bold"),
              "unknown": ("?", "dim"), "running?": ("?", "dim"), "exited": ("○", "dim")}


def _state_cell(st):
    look = STATE_LOOK.get(st)
    label = st.replace("_", " ")
    return (f"{look[0]} {label}", *look[1:]) if look else f"  {label}"


def _name_cell(name):
    machine, short = remote.split(name)
    return [(machine + ":", "dim"), short] if machine else name


def _ls_cells(rows, local=False):
    """`grovy ls` rows (NAME, STATE, PATH) as table cells; this machine's paths with ~ for the home folder."""
    return [[_name_cell(n), _state_cell(st), tui.short(p) if local else p] for n, st, p in rows]


def _ls_table(rows, header, widths=(), local=False):
    return tui.table(_ls_cells(rows, local), header=header, widths=widths, cut_start=(2,))


def _ls_more(shown, mine, rows, head):
    """Other machines' rows, after this machine's `shown` lines are on the screen. When they need wider columns,
    the whole table is drawn again in place so it stays one table, but only if what was shown is surely still on
    the screen and took one line each (else they follow as a block of their own, lined up as far as they can be)."""
    lines, _ = tui.table(_ls_cells(mine, True) + _ls_cells(rows), header=head, cut_start=(2,))
    if lines[:len(shown)] == shown:
        return print("\n".join(lines[len(shown):]))
    size = shutil.get_terminal_size((80, 24))
    if len(shown) < size.lines - 1 and all(tui.cell_width(x) < size.columns for x in shown):
        sys.stdout.write(f"\x1b[{len(shown)}A\x1b[J")
        return print("\n".join(lines))
    print("\n".join(_ls_table(rows, None, tui.table(_ls_cells(mine, True), header=head)[1])[0]))


def _stdin_tty():
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def cmd_ls(a):
    # On a terminal (and without NO_COLOR or --plain): a coloured table. Anywhere else the output is the plain
    # whitespace columns it always was, byte for byte: remote.trunk_lines parses `grovy ls --here` from a graft,
    # and scripts may too.
    fancy = tui.color_on(sys.stdout) and not getattr(a, "plain", False)
    head = ["NAME", "STATE", "PATH"]
    machine = getattr(a, "machine", None)
    if machine:   # another machine's sessions only
        remote.not_in_session(f"grovy ls {machine}")   # (from a session: grovy session list --machine NAME)
        kind, where = remote.resolve(machine.rstrip(":"))
        if kind == "trunk":   # with a terminal at both ends, the trunk's grovy gets one too (ssh -t): its colours
            return remote.on_trunk(where, ["ls"], tty=fancy and _stdin_tty())
        rows, notes = remote.peer_lines(machine.rstrip(":"))
        if fancy:
            print("\n".join(_ls_table(rows, head)[0] if rows else [tui.paint("no sessions", "dim")]))
        for r in rows if not fancy else ():
            print(f"{r[0]:<16} {r[1]:<12} {r[2]}")
        for n in notes:
            tui.caution(n)
        return 0
    reg, live = sessions.registry(), tmuxctl.tmux_managed()
    refused = None
    try:
        reply = client.sock_request({"type": "status"}) or {}
        status = reply.get("sessions", {})
        if "sessions" not in reply and isinstance(reply.get("error"), str):   # the grants don't let you list them
            status, refused = None, reply["error"]
    except (OSError, ValueError):
        status = None
    names = sorted(set(reg) | set(live))
    got = {}

    def others():
        if core.env("SESSION"):   # read with this machine's key to them: past the grants a session is held to
            got.update(rows=[], notes=[])
            return
        rows, notes = remote.peer_lines()
        host = remote.trunk_host()
        if host:
            r, n = remote.trunk_lines(host)
            rows, notes = rows + r, notes + n
        got.update(rows=rows, notes=notes)
        completion.remember([r[0] for r in rows])   # tab's names, fresh for free
    asking = threading.Thread(target=others, daemon=True)
    if not getattr(a, "here", False):
        asking.start()   # a trunk's grafts (a graft's trunk), asked while this machine's own sessions are printed
    mine = []
    for n in names:
        if n not in live:
            st = "exited"
        elif status is None:
            st = "running?"  # daemon down: tmux says alive, Claude state unknown
        else:
            st = status.get(n, {}).get("state", "unknown")
        mine.append((n, st, reg.get(n, {}).get("cwd", "?")))
    shown = []
    if fancy and mine:   # printed at once: other machines' rows follow when they answer (_ls_more)
        shown = _ls_table(mine, head, local=True)[0]
        print("\n".join(shown))
    elif mine:
        print(f"{'NAME':<16} {'STATE':<12} PATH")
    for n, st, cwd in mine if not fancy else ():
        print(f"{n:<16} {st:<12} {cwd}")
    sys.stdout.flush()
    if asking.is_alive():
        asking.join(remote.LS_TIMEOUT + 2)   # peer_lines has its own deadline; never wait past it
    rows, notes = got.get("rows", []), got.get("notes", [])
    if fancy and rows:
        _ls_more(shown, mine, rows, head) if mine else print("\n".join(_ls_table(rows, head)[0]))
    elif rows and not names:
        print(f"{'NAME':<16} {'STATE':<12} PATH")
    for r in rows if not fancy else ():
        print(f"{r[0]:<16} {r[1]:<12} {r[2]}")
    if not names and not rows:
        print(tui.paint("no sessions", "dim") if fancy else "no sessions")
    for n in notes:
        tui.caution(n)
    if refused:
        tui.caution(f"grovyd refused to list the sessions ({refused}): state shown from tmux only")
        return 1
    if status is None:
        tui.caution("(grovyd not reachable: state shown from tmux only)")
    return 0


def take_grant_flags(a, argv):
    """`grovy new NAME PATH --ask RULE ...`: argparse hands everything after PATH to claude, so grovy's own grant
    flags written there are taken back out here, up to the first `--` of the command line as typed (`argv`: argparse
    drops a `--` right after PATH). After `--` everything is claude's; write claude's own arguments there, so one
    whose value happens to be "--deny" stays claude's."""
    for k in ("allow", "ask", "deny"):   # our own lists: argparse's append shares its default between parses
        setattr(a, k, list(getattr(a, k, None) or []))
    rest = list(a.claude_args)
    theirs = len(argv) - argv.index("--") - 1 if "--" in argv else 0   # typed after the first `--`: claude's
    mine, tail = rest[:len(rest) - theirs], rest[len(rest) - theirs:]
    out, i = [], 0
    while i < len(mine):
        x = mine[i]
        if x == "--":
            out += mine[i:]
            break
        k, eq, v = x.partition("=")
        if k in ("--allow", "--ask", "--deny"):
            if not eq:
                if i + 1 >= len(mine) or mine[i + 1] == "--":
                    core.die(f"{k} needs a rule, e.g. {k} 'session.stop(self)'")
                v, i = mine[i + 1], i + 1
            getattr(a, k[2:]).append(v)
        elif x == "--strict":
            a.strict = True
        else:
            out.append(x)
        i += 1
    a.claude_args = out + tail


def new_grants(a):
    """--allow/--ask/--deny/--strict as a session's own grants, checked now; None when none was given."""
    from . import grants
    g = {k: getattr(a, k, None) or [] for k in ("allow", "ask", "deny")}
    g = {k: v for k, v in g.items() if v}
    if getattr(a, "strict", False):
        g["defaults"] = False
    if not g:
        return None
    try:
        grants.parse(g, "grants")
    except grants.GrantsError as e:
        core.die(str(e))
    return g


DOWN = object()   # _command's answer when grovyd isn't there (or predates the command): act directly instead


def grovyd_running():
    """Whether grovyd says it runs ($STATE/grovyd.pid names a live grovy daemon). Found through the state folder
    itself, so another spelling of its path (which moves a long path's socket) still finds it."""
    try:
        with open(os.path.join(core.state_dir(), "grovyd.pid")) as f:
            pid = int(json.load(f)["pid"])
        os.kill(pid, 0)
    except (OSError, ValueError, KeyError, TypeError):
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"serve" in f.read()   # a reused pid isn't grovyd
    except OSError:
        return True   # (no /proc: alive is all we can tell)


def check_start_env():
    """`grovy new/resume` through grovyd start Claude with grovyd's environment, not this shell's: refuse when they
    differ in what matters (which claude, GROVY_WIDGETS, GROVY_HOME), rather than start something else than asked."""
    try:
        theirs = (client.sock_request({"type": "status"}) or {}).get("start_env")
    except (OSError, ValueError):
        return
    if not isinstance(theirs, dict):
        return   # a grovyd from before it says
    from . import claude
    mine = {"claude": shutil.which(claude.claude_cmd()), "widgets": core.env("WIDGETS"), "home": core.home_env()}
    what = {"claude": "claude (GROVY_CLAUDE, PATH)", "widgets": "GROVY_WIDGETS", "home": "GROVY_HOME"}

    def same(k, a, b):   # paths as the files they name: a symlinked claude, ~ against /home/you
        if k in ("claude", "home") and isinstance(a, str) and isinstance(b, str):
            return os.path.realpath(os.path.expanduser(a)) == os.path.realpath(os.path.expanduser(b))
        return a == b
    diff = [k for k in mine if not same(k, theirs.get(k), mine[k]) and not (k == "claude" and not (mine[k] and theirs.get(k)))]
    if diff:
        core.die("grovyd starts sessions with its own environment, and its " + ", ".join(
            f"{what[k]} is {theirs.get(k)!r}, not {mine[k]!r}" for k in diff)
                 + ": make them the same (or restart grovyd with yours)")
    # Never passed on from here (a PYTHONPATH picks the code the session's hooks run, and grovyd decides the
    # permission timeout): only said, so a difference isn't a surprise later.
    paths = lambda v: [p for p in (v or "").split(os.pathsep) if p and p != core.HERE]   # noqa: E731
    notes = []
    if "pythonpath" in theirs and paths(theirs.get("pythonpath")) != paths(os.environ.get("PYTHONPATH")):
        notes.append(f"PYTHONPATH {theirs.get('pythonpath') or '(none)'!s}")
    if "permission_timeout" in theirs and theirs.get("permission_timeout") != core.PERMISSION_TIMEOUT:
        notes.append(f"GROVY_PERMISSION_TIMEOUT {theirs.get('permission_timeout')}")
    if notes:
        tui.caution("note: the session gets grovyd's environment, not this shell's: " + ", ".join(notes)
                    + " (set them where grovyd starts, or stop grovyd first: grovy new then starts it itself)")


def _answers(timeout=3.0):
    """Whether grovyd answers a quick status message (it is busy, not wedged)."""
    try:
        return isinstance(client.sock_request({"type": "status"}, timeout=timeout), dict)
    except (OSError, ValueError):
        return False


def _pre_command_daemon():
    """Whether the grovyd answering is one from before commands (still running an older grovy after an update, not
    restarted yet): it closes on a {"type": "cmd"} without a word, having done nothing. Its status lacks start_env."""
    try:
        st = client.sock_request({"type": "status"}, timeout=3.0)
    except (OSError, ValueError):
        return False
    return isinstance(st, dict) and "start_env" not in st


def _command(name, args, timeout=60.0, direct_on_timeout=False, machine=None, hint=""):
    """Run one of grovyd's commands for an older verb (`grovy kill` is session.stop), so grants and who is calling
    apply as for `grovy session stop`. Returns its result; dies with its error; DOWN only when grovyd isn't running
    (nothing listens on its socket and no grovyd.pid names a live one) or is older than the command: then the verb
    does it directly, as it always did. A refusal is never a reason to do it anyway. direct_on_timeout (`grovy kill`
    only): a grovyd that doesn't answer in time is passed by, with a note (a way out of a wedged daemon)."""
    msg = {"type": "cmd", "name": name, "args": args, "session": core.env("SESSION"), "timeout": timeout,
           **({"machine": machine} if machine else {})}
    try:
        msg["cwd"] = os.getcwd()
    except OSError:
        pass
    try:
        reply = client.sock_request(msg, timeout=timeout)
    except (FileNotFoundError, ConnectionRefusedError):
        if grovyd_running():
            core.die(f"grovyd is running but its socket ({core.client_sock_path()}) isn't reachable from here: is "
                     "GROVY_STATE_DIR the same as grovyd's?")
        return DOWN
    except TimeoutError:
        if direct_on_timeout and not _answers():   # slow (an ask on the phone, say) is not wedged: only a dead socket
            print(f"grovy: grovyd gave no answer within {timeout:g}s, nor to a quick status: doing it directly",
                  file=sys.stderr)
            return DOWN
        core.die(f"grovyd gave no answer within {timeout:g}s (it may still finish: see grovy ls)")
    except OSError as e:
        core.die(f"grovyd: {e}")
    except ValueError:
        core.die("grovyd sent an answer that isn't JSON")
    err = reply.get("error") if isinstance(reply, dict) else None
    if reply is None and _pre_command_daemon():   # an older grovyd ignores the message: nothing was done
        return DOWN
    if reply is None:   # it may have run: never do it a second time
        core.die("grovyd closed the connection without answering (it may have done it: see grovy ls)")
    if isinstance(err, str):   # a grovyd from before commands
        return DOWN
    if isinstance(err, dict):
        if err.get("code") == "not_found" and str(err.get("message", "")).startswith("no command"):
            return DOWN   # a grovyd from before this command (not restarted since an update)
        core.die(str(err.get("message") or err.get("code") or "failed") + (hint if err.get("code") == "denied" else ""))
    return reply.get("result")


def cmd_new(a):
    g = new_grants(a)
    extra = [x for x in a.claude_args if x != "--"][:20]
    path = os.path.realpath(os.path.expanduser(a.path))
    check_start_env()
    got = _command("session.new", dict({"name": a.name, "path": path, "args": extra},
                                       **({"grants": g} if g is not None else {})))
    if got is DOWN:   # grovyd isn't running: start it ourselves (it picks the session up when it starts)
        try:
            sessions.start_session(a.name, a.path, extra, grants=g)
            sessions.check_started(a.name, a.path, extra)
        except (ValueError, RuntimeError) as e:
            core.die(str(e))
    tui.done(f"started {a.name} in tmux session {tmuxctl.tmux_name(a.name)}", f"  (grovy attach {a.name})")
    if not projects.folder_trusted(a.path):
        tui.caution(f"note: Claude hasn't been trusted in this folder yet, so it is showing the workspace-trust dialog\n"
                    f"and grovy sees nothing until you accept it once: grovy attach {a.name}")
    return 0


def cmd_resume(a):
    check_start_env()
    got = _command("session.resume", dict({"session": a.name}, **({"fresh": True} if a.fresh else {})))
    if got is not DOWN:
        tui.done((got or {}).get("status") or f"resumed {a.name}")
        return 0
    try:
        tui.done(sessions.resume_session(a.name, a.fresh))
    except (ValueError, RuntimeError) as e:
        core.die(str(e))
    return 0


def cmd_attach(a):
    if not tmuxctl.tmux_alive(a.name):
        core.die(f"no live managed session {a.name!r}" +
                 (f" here (the trunk's: grovy attach trunk:{a.name})" if remote.trunk_host() else ""))
    verb = "switch-client" if os.environ.get("TMUX") else "attach-session"
    os.execvp("tmux", ["tmux", verb, "-t", "=" + tmuxctl.tmux_name(a.name)])


def cmd_kill(a):
    if _command("session.stop", {"session": a.name}, timeout=30.0, direct_on_timeout=True) is DOWN:
        try:
            sessions.kill_session(a.name)
        except (ValueError, RuntimeError) as e:
            core.die(str(e))
    tui.done(f"killed {a.name}")
    return 0


def cmd_rename(a):
    if _command("session.rename", {"session": a.name, "name": a.new}) is DOWN:
        try:   # a grovyd from before commands: its older message (checked as session.rename)
            reply = client.sock_request({"type": "rename", "old": a.name, "new": a.new})
            if reply and reply.get("error"):
                core.die(reply["error"])
        except (OSError, ValueError):  # daemon not running: rename on our own
            try:
                sessions.rename_session(a.name, a.new)
            except (ValueError, RuntimeError) as e:
                core.die(str(e))
    tui.done(f"renamed {a.name} -> {a.new}")
    return 0


def cmd_forget(a):
    if _command("session.remove", {"session": a.name}) is not DOWN:
        if tui.color_on(sys.stdout):   # silent elsewhere, as it always was
            tui.done(f"forgot {a.name}")
        return 0
    if tmuxctl.tmux_alive(a.name):
        core.die(f"{a.name} is running; kill it first")
    with sessions.registry_locked() as reg:
        if reg.pop(a.name, None) is None:
            core.die(f"unknown session {a.name!r}")
    client.notify_daemon({"type": "refresh"})
    if tui.color_on(sys.stdout):   # silent elsewhere, as it always was
        tui.done(f"forgot {a.name}")
    return 0


def cmd_logs(a):
    try:
        sys.stdout.write(tmuxctl.capture(a.name, a.lines))
    except (ValueError, RuntimeError) as e:
        core.die(str(e))
    return 0


def cmd_serve(a):
    import grovyd
    return grovyd.serve(a.bind, a.port)


def _page_error(msg):
    print(tui.paint("grovy page:", "red", "bold", stream=sys.stderr) + f" {msg}", file=sys.stderr)


def cmd_page(a):
    """Publish an HTML page to the phone (a sandboxed local "artifact"), or list/remove this session's pages."""
    session = a.session or core.env("SESSION")
    if a.op == "ls" and a.all:
        session = None
    elif not session:
        _page_error("no session: run this inside a grovy session or pass --session NAME")
        return 2
    msg = {"type": "page", "op": a.op, "session": session}
    if a.op == "publish":
        try:
            with open(a.file, "rb") as f:
                html = f.read().decode("utf-8", "surrogateescape")
        except OSError as e:
            _page_error(e)
            return 1
        stem = os.path.splitext(os.path.basename(a.file))[0]
        msg.update(html=html, title=a.title, name=a.name or re.sub(r"[^A-Za-z0-9_.-]", "-", stem).lstrip("-._")[:64] or "page")
    elif a.op == "rm":
        msg["name"] = a.name
    try:
        reply = client.sock_request(msg, timeout=30) or {}
    except (OSError, ValueError) as e:
        _page_error(f"daemon unreachable ({e})")
        return 1
    if "error" in reply:
        _page_error(reply["error"])
        return 1
    res = reply.get("ok")
    if a.op == "publish":
        print(f"published {res['name']} (version {res['version']}): it's in the chat on the phone. {res.get('url', '')}")
    elif a.op == "ls" and tui.color_on(sys.stdout):
        rows = [([p["session"]] if a.all else []) + [p["name"], (f"v{p['version']}", "dim"),
                                                     ("shared", "cyan") if (p.get("shared") or p.get("share")) else "", p["title"]]
                for p in res]
        print("\n".join(tui.table(rows, header=(["SESSION"] if a.all else []) + ["NAME", "VER", "", "TITLE"])[0]
                        if res else [tui.paint("no pages", "dim")]))
    elif a.op == "ls":
        for p in res:
            print((f"{p['session']:<16} " if a.all else "") + f"{p['name']:<24} v{p['version']:<4} "
                  + ("shared  " if (p.get("shared") or p.get("share")) else "        ") + p["title"])
        if not res:
            print("no pages")
    else:
        print(res)
    return 0


def cmd_x(a):
    """Run a plugin's `grovy x PLUGIN ...` command: forward it to the daemon and print what the plugin returns."""
    msg = {"type": "plugin", "plugin": a.plugin, "args": a.args, "session": core.env("SESSION"), "cwd": os.getcwd()}
    try:
        reply = client.sock_request(msg, timeout=40) or {}   # a command gets the plugin route deadline (30s) plus slack
    except (OSError, ValueError) as e:
        print(f"grovy x: daemon unreachable ({e})", file=sys.stderr)
        return 1
    if "error" in reply:
        print(f"grovy x {a.plugin}: {reply['error']}", file=sys.stderr)
        return 1
    code = reply.get("code", 200)
    out = reply.get("out", "")
    if out:
        print(out, file=sys.stdout if code == 200 else sys.stderr)
    return 0 if code == 200 else (code if 1 <= code < 256 else 1)


def _live_cli(key, spec, status="running", message=None):
    """Live widget from the command line: report problems on stderr, but never fail the caller's pipeline."""
    if not scriptlib.active():
        print("grovy: not in a grovy session; nothing shown", file=sys.stderr)
        return 0
    r = scriptlib._live_send(key, spec, status, message)
    if r is None:
        print("grovy: the grovy daemon is unreachable; nothing shown", file=sys.stderr)
    return 0


def _status(a):
    return ("failed", a.failed) if a.failed is not None else ("done", None) if a.done else ("running", None)


IMAGE_MAGIC = {"png": (b"\x89PNG\r\n\x1a\n",), "jpg": (b"\xff\xd8\xff",), "jpeg": (b"\xff\xd8\xff",),
               "gif": (b"GIF87a", b"GIF89a"), "webp": (b"RIFF",)}
MAX_IMAGE = 20 * 1024 * 1024


def cmd_image(a):
    """Keep a copy of an image for the phone and print the widget block that shows it in a reply."""
    session = a.session or core.env("SESSION")
    if not session or not core.valid_name(session):
        print("grovy image: no session: run this inside a grovy session or pass --session NAME", file=sys.stderr)
        return 2
    ext = a.file.rsplit(".", 1)[-1].lower() if "." in os.path.basename(a.file) else ""
    if ext not in IMAGE_MAGIC:
        print("grovy image: only .png, .jpg, .gif and .webp files can be shown", file=sys.stderr)
        return 2
    try:
        with open(a.file, "rb") as f:
            data = f.read(MAX_IMAGE + 1)
    except OSError as e:
        print(f"grovy image: {e}", file=sys.stderr)
        return 1
    if len(data) > MAX_IMAGE:
        print(f"grovy image: larger than {MAX_IMAGE // 2**20} MB; make it smaller first", file=sys.stderr)
        return 2
    if not data.startswith(IMAGE_MAGIC[ext]) or (ext == "webp" and data[8:12] != b"WEBP"):
        print(f"grovy image: {a.file} is not a .{ext} image", file=sys.stderr)
        return 2
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(a.file)).strip("._-")[:80] or "image." + ext
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(2).hex()}-{safe}"
    d = os.path.join(core.state_dir(), "images", session)
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(d, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    spec = {"type": "image", "src": f"{session}/{name}"}
    if a.caption:
        spec["caption"] = a.caption
    print("```widget\n" + json.dumps(spec, ensure_ascii=False) + "\n```")
    return 0


def cmd_note(a):
    return _live_cli(scriptlib._live_key(), {"type": "note", "text": " ".join(a.text), "tone": a.tone, "title": a.title}, "done")


def cmd_show(a):
    src = sys.stdin.read() if a.json == "-" else a.json
    try:
        spec = json.loads(src)
    except ValueError as e:
        print(f"grovy show: not valid JSON: {e}", file=sys.stderr)
        return 2
    status, message = _status(a)
    return _live_cli(a.key or scriptlib._live_key(), spec, status if a.key else "done", message)


def cmd_progress(a):
    item = {"label": a.label or "", "value": a.value}
    if a.max is None:
        item["indeterminate"] = True
    else:
        item["max"] = a.max
    if a.note:
        item["note"] = a.note
    status, message = _status(a)
    return _live_cli(a.key, {"type": "progress", "title": a.title, "items": [item], "eta": True}, status, message)


def cmd_twig(a):
    """Try a twig expression locally (no daemon): compile, check against a schema if given, run, print JSON."""
    from . import twig

    def arg(text, what):
        try:
            return json.loads(text)
        except ValueError as e:
            core.die(f"--{what}: not JSON ({e})")

    if a.expr is None or a.expr == "-":   # the REPL (grovylib/repl.py): interactive, or lines from stdin
        from . import repl
        if a.expr is None and sys.stdin.isatty():
            return repl.interactive(machine=a.machine, as_json=a.json)
        return repl.from_stdin(machine=a.machine, as_json=a.json)
    src = a.expr
    try:
        maybe = json.loads(src)
    except ValueError:
        maybe = None
    try:
        if isinstance(maybe, list) and maybe[:1] == ["twig"]:   # a core, as stored or shipped
            code, pos = maybe, None
            twig.validate(code)
        else:
            code, pos = twig.parse(src)
    except (twig.TwigError, twig.CoreError) as e:
        core.die(str(e))
    if a.core or a.print:
        print(json.dumps(code, ensure_ascii=False) if a.core else twig.to_text(code))
        return 0
    if a.schema or a.env_schema:
        errors = twig.check(code, input=arg(a.schema, "schema") if a.schema else None,
                            env=arg(a.env_schema, "env-schema") if a.env_schema else None, positions=pos)
        if errors:
            core.die("; ".join((f"{e['line']}:{e['col']}: " if e["line"] else "") + e["message"] for e in errors))
    kw = {"fuel": a.fuel}
    if a.input is not None:
        kw["input"] = arg(a.input, "input")
    if a.env is not None:
        kw["env"] = arg(a.env, "env")
    if isinstance(kw.get("env", {}), dict) and "now" not in kw.get("env", {}) and twig._free_in(code[2], "now"):
        kw["env"] = dict(kw.get("env") or {}, now=time.time())   # the frontend's clock: twig has none
    out = twig.run(code, **kw)
    print(json.dumps(out, ensure_ascii=False))
    return 1 if isinstance(out, dict) and "$err" in out and len(out) == 1 else 0


def cmd_tail(a):
    """Copy stdin to stdout unchanged, showing its last lines live on the phone."""
    w = scriptlib.Log(a.title, a.lines, a.key)
    out = sys.stdout.buffer
    try:
        for line in iter(sys.stdin.buffer.readline, b""):
            try:
                out.write(line)
                out.flush()
            except BrokenPipeError:   # downstream closed: keep reading so the producer isn't killed by us
                out = open(os.devnull, "wb")
            w.write(line)
    except KeyboardInterrupt:
        w._close("stopped", "interrupted")
        return 130
    w.done()
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="grovy", description="Minimal Claude Code session manager")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("new", help="start Claude Code in a new tmux session")
    s.add_argument("name"), s.add_argument("path")
    for kind in ("allow", "ask", "deny"):   # this session's own grants (grovylib/grants.py), kept for its resumes
        s.add_argument("--" + kind, action="append", default=[], metavar="RULE",
                       help=f"{kind} grovy commands for this session, e.g. 'session.stop(self)' (repeatable)")
    s.add_argument("--strict", action="store_true",
                   help="grovy commands not allowed by a rule are denied (default: all but what you deny or ask)")
    s.add_argument("claude_args", nargs=argparse.REMAINDER, help="extra claude arguments, after --")
    s.set_defaults(fn=cmd_new)
    s = sub.add_parser("ls", help="list sessions (a trunk's grafts' or a graft's trunk's too; `ls MACHINE` for one "
                       "other machine only)")
    s.add_argument("machine", nargs="?", help="pc (a graft, on its trunk) or trunk (on a graft)")
    s.add_argument("--here", action="store_true", help="this computer's sessions only")
    s.add_argument("--plain", action="store_true", help="plain columns, as when the output isn't a terminal")
    s.set_defaults(fn=cmd_ls)
    for cmd, fn, h in (("attach", cmd_attach, "attach to the tmux session"),
                       ("kill", cmd_kill, "terminate a session"),
                       ("forget", cmd_forget, "remove an exited session from the registry")):
        s = sub.add_parser(cmd, help=h)
        s.add_argument("name")
        s.set_defaults(fn=fn)
    s = sub.add_parser("rename", help="rename a session (works while it runs)")
    s.add_argument("name"), s.add_argument("new")
    s.set_defaults(fn=cmd_rename)
    s = sub.add_parser("resume", help="restart an exited session, resuming its Claude conversation")
    s.add_argument("name"), s.add_argument("--fresh", action="store_true", help="start a new conversation")
    s.set_defaults(fn=cmd_resume)
    s = sub.add_parser("logs", help="print recent tmux scrollback")
    s.add_argument("name"), s.add_argument("-n", "--lines", type=int, default=200)
    s.set_defaults(fn=cmd_logs)
    s = sub.add_parser("shell", help="a login shell on another machine (pc on a trunk, trunk on a graft), in tmux: "
                       "C-b d leaves it running, the next grovy shell joins it")
    s.add_argument("machine", nargs="?")
    s.set_defaults(fn=remote.cmd_shell)
    s = sub.add_parser("serve", help="run the daemon")
    s.add_argument("--bind", default=core.env("BIND", "127.0.0.1"))
    s.add_argument("--port", type=int, default=core.env_int("PORT", 7333))
    s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("statusline", help="(called by Claude Code) forward status info, print the user's status line")
    s.add_argument("name")
    s.set_defaults(fn=lambda a: hook.cmd_statusline(a.name))
    s = sub.add_parser("hook", help="(called by Claude Code) process one hook event from stdin")
    s.add_argument("name")
    s.set_defaults(fn=lambda a: hook.cmd_hook(a.name))
    setupflow.add_parser(sub)
    s = sub.add_parser("page", help="publish an HTML page to the phone (sandboxed), or list/remove pages")
    ps = s.add_subparsers(dest="op", required=True)
    pp = ps.add_parser("publish", help="publish FILE; publishing the same name again updates it")
    pp.add_argument("file"), pp.add_argument("--title"), pp.add_argument("--name", help="default: the file name")
    pr = ps.add_parser("rm", help="remove a page")
    pr.add_argument("name")
    pl = ps.add_parser("ls", help="list pages")
    pl.add_argument("--all", action="store_true", help="pages of every session")
    for x in (pp, pr, pl):
        x.add_argument("--session", help="default: $GROVY_SESSION")
        x.set_defaults(fn=cmd_page)
    s = sub.add_parser("call", help="run one of grovy's commands with JSON arguments: grovy call session.get "
                                    "'{\"session\": \"t1\"}' (prints JSON; grovy help lists the commands)")
    s.add_argument("name"), s.add_argument("args", nargs="?", help="a JSON object (or @FILE, @- for stdin)")
    s.add_argument("--timeout", default="30", help="seconds to wait for the answer (default 30)")
    s.add_argument("--compact", action="store_true", help="print the JSON on one line")
    s.add_argument("--machine", help="run it on another machine (a peer: grovy peer ls)")
    s.set_defaults(fn=cmdcli.cmd_call)
    s = sub.add_parser("help", help="grovy's commands: grovy help, grovy help NOUN, grovy help NOUN.VERB")
    s.add_argument("what", nargs="*")
    s.add_argument("--json", action="store_true", help="the description as JSON (argument schemas included)")
    s.add_argument("--machine", help="another machine's commands (a peer: grovy peer ls)")
    s.set_defaults(fn=cmdcli.cmd_help)
    s = sub.add_parser("mcp", help="serve grovy's commands as MCP tools on stdin/stdout (for an MCP client to start; "
                                   "off unless one does)")
    s.set_defaults(fn=mcp.cmd_mcp)
    s = sub.add_parser("x", help="run a plugin command: grovy x PLUGIN [args...] (e.g. grovy x share FILE)")
    s.add_argument("plugin"), s.add_argument("args", nargs=argparse.REMAINDER, help="arguments passed to the plugin")
    s.set_defaults(fn=cmd_x)
    s = sub.add_parser("image", help="keep a copy of an image for the phone; prints the widget block to put in a reply")
    s.add_argument("file"), s.add_argument("--caption"), s.add_argument("--session", help="default: $GROVY_SESSION")
    s.set_defaults(fn=cmd_image)
    s = sub.add_parser("note", help="show a markdown note in this session's phone chat, now")
    s.add_argument("text", nargs="+"), s.add_argument("--title"), s.add_argument("--tone", choices=("ok", "warn", "bad"))
    s.set_defaults(fn=cmd_note)
    s = sub.add_parser("show", help="show a widget (JSON, or - for stdin); with --key, later calls update it")
    s.add_argument("json"), s.add_argument("--key")
    s = [s, sub.add_parser("progress", help="show or update a live progress bar: grovy progress KEY VALUE --max N")]
    s[1].add_argument("key"), s[1].add_argument("value", type=float), s[1].add_argument("--max", type=float)
    s[1].add_argument("--title"), s[1].add_argument("--label"), s[1].add_argument("--note")
    for x, fn in zip(s, (cmd_show, cmd_progress)):
        g = x.add_mutually_exclusive_group()
        g.add_argument("--done", action="store_true", help="mark it finished")
        g.add_argument("--failed", metavar="MESSAGE", help="mark it failed")
        x.set_defaults(fn=fn)
    s = sub.add_parser("tail", help="copy stdin to stdout, showing its last lines live on the phone")
    s.add_argument("--title"), s.add_argument("--lines", type=int, default=40), s.add_argument("--key")
    s.set_defaults(fn=cmd_tail)
    s = sub.add_parser("twig", help="a shell over grovy's commands and twig (no EXPR; `-`: lines from stdin), or try "
                       "one expression locally: grovy twig '_.cpu > 50' --input '{\"cpu\": 60}'")
    s.add_argument("expr", nargs="?", help="twig source, or a core as JSON; none (or -) for the REPL")
    s.add_argument("--json", action="store_true", help="REPL: print each result as one JSON line")
    s.add_argument("--machine", help="REPL: run commands on this machine (a peer) unless a line says @OTHER")
    s.add_argument("--input", help="JSON the expression (a function) is applied to")
    s.add_argument("--env", help="a JSON object: the free variables")
    s.add_argument("--schema", help="check against this input schema (JSON) first")
    s.add_argument("--env-schema", help="check the free variables against this object schema (JSON)")
    s.add_argument("--fuel", type=int, default=1_000_000, help="the evaluation budget (default 1000000)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--core", action="store_true", help="print the compiled core instead of running it")
    g.add_argument("--print", action="store_true", help="print the core back as text instead of running it")
    s.set_defaults(fn=cmd_twig)
    s = sub.add_parser("tls", help="optional HTTPS: make a certificate for the name grovy is opened by")
    ts = s.add_subparsers(dest="op", required=True)
    ti = ts.add_parser("init", help="create (or renew) the certificate; phones install it again each time")
    ti.add_argument("--name", action="append", help="host name or IP address the phone opens grovy by (repeatable; "
                    "default: this machine's full host name)")
    ti.set_defaults(fn=install.cmd_tls)
    cleanup.add_parser(sub)
    update.add_parser(sub)
    sub.add_parser("doctor", help="check dependencies and connectivity").set_defaults(fn=install.cmd_doctor)
    sub.add_parser("url", help="print the web UI link(s), including the login token").set_defaults(fn=install.cmd_url)
    from . import tunnel   # imported here: hooks never load it
    tunnel.add_parser(sub)
    completion.add_parser(sub)
    return p


def main(argv=None):
    """grovy's command line. Output into a pipe closed early (`grovy stream get ID | head`) ends it quietly, with the
    exit code a shell gives a program killed by SIGPIPE (141), never a traceback."""
    try:
        return _main(argv)
    except BrokenPipeError:
        try:   # what is still buffered would fail again at exit: stdout goes nowhere from now on
            fd = os.open(os.devnull, os.O_WRONLY)
            os.dup2(fd, sys.stdout.fileno())
            os.close(fd)
        except (OSError, ValueError, AttributeError):
            pass
        return 141


def _main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["__complete"]:   # bash's tab (grovy completion bash)
        return completion.complete(argv[1:])
    parser = build_parser()
    legacy = set(next(x for x in parser._actions if isinstance(x, argparse._SubParsersAction)).choices)
    code = cmdcli.dispatch(argv, legacy)   # `grovy NOUN VERB ...`: one of grovy's commands (grovylib/cmdcli.py)
    if code is not None:
        return code
    a = parser.parse_args(argv)
    if a.cmd == "new":
        take_grant_flags(a, argv)
    if a.cmd in remote.COMMANDS and remote.split(getattr(a, "name", None))[0]:
        return remote.run(a)   # MACHINE:NAME: another machine's session
    if a.cmd in remote.COMMANDS and a.cmd != "new" and not here(a.name):
        found, notes = remote.find(a.name)   # a plain name that's only on another machine works as well
        if len(found) == 1:
            print(f"({a.name} is {found[0]})", file=sys.stderr)
            a.name = found[0]
            return remote.run(a)
        if found:
            core.die(f"{a.name!r} is on more than one machine: say which, " + " or ".join(found))
        for n in notes:
            print(n, file=sys.stderr)
    return a.fn(a)


def here(name):
    """A session of this computer's (registered, or running in tmux)."""
    return name in sessions.registry() or tmuxctl.tmux_alive(name)
