"""The CLI on sessions of another machine: `grovy attach pc:NAME`, `grovy ls`, `grovy kill pc:NAME`, ...

`MACHINE:NAME` (a session name never holds a colon) picks the machine:
  * on a trunk, MACHINE is one of its grafts (peers.json): the command goes straight to that graft's grovy through
    its tunnel socket, with the token from peers.json (the daemon isn't involved). attach is relayed by the graft's
    grovy (grovylib/terminal.py), when it allows it.
  * on a graft, MACHINE is `trunk`: the command runs on the trunk over your usual ssh (`ssh -t TRUNK grovy ...`).
`grovy ls` on a trunk lists its grafts' sessions after its own; `grovy ls trunk` on a graft lists the trunk's.
"""
import http.client
import json
import os
import re
import shlex
import subprocess
import sys

from . import client, core, install, peers, terminal, tui

COMMANDS = ("attach", "logs", "kill", "resume", "forget", "rename", "new")
FIND_GROVY = 'g="$HOME/.local/bin/grovy"; [ -x "$g" ] || g=grovy; exec "$g" '


def split(target):
    """('MACHINE', 'NAME') for MACHINE:NAME, else (None, target)."""
    if isinstance(target, str) and ":" in target:
        m, _, n = target.partition(":")
        return m, n
    return None, target


def trunk_host():
    g = install.read_record().get("graft")
    return g.get("trunk") if isinstance(g, dict) else None


def resolve(machine):
    """('peer', Peer) or ('trunk', host); dies with what exists otherwise."""
    conf, _ = peers.read_config()
    if machine in conf:
        return "peer", peers.Peer(machine, conf[machine], None)
    if machine == "trunk" and trunk_host():
        return "trunk", trunk_host()
    known = sorted(conf) + (["trunk"] if trunk_host() else [])
    core.die(f"no machine named {machine!r}" + (f" (known: {', '.join(known)})" if known else
                                                " (this computer has no grafts, and isn't grafted onto a trunk)"))


def on_trunk(host, argv, tty=False):
    """Run `grovy ARGV` on the trunk over your usual ssh, taking this terminal over (exec)."""
    if not peers.HOST_RE.fullmatch(host) or host.startswith("-"):
        core.die(f"bad trunk address {host!r} in the setup record")
    cmd = "sh -c " + shlex.quote(FIND_GROVY + " ".join(shlex.quote(a) for a in argv))
    os.execvp("ssh", ["ssh", *(["-t"] if tty else []), *peers.COMMAND_OPTS, "--", host, cmd])


def cmd_shell(a):
    """`grovy shell MACHINE`: a login shell on another machine, in its tmux session terminal.SHELL_SESSION (joined
    if it's there: a dropped link loses nothing). A graft's through its grovy (its terminal yes); the trunk's over
    your usual ssh."""
    where = machines_here()
    if not a.machine:
        core.die("which machine? " + (", ".join(where) if where else
                                      "(this computer has no grafts, and isn't grafted onto a trunk)"))
    kind, target = resolve(a.machine.rstrip(":"))
    if kind == "trunk":
        if not peers.HOST_RE.fullmatch(target) or target.startswith("-"):
            core.die(f"bad trunk address {target!r} in the setup record")
        return os.execvp("ssh", ["ssh", "-t", *peers.COMMAND_OPTS, "--", target,
                                 f"exec tmux new-session -A -s {terminal.SHELL_SESSION}"])
    try:
        return terminal.attach(target, None)
    except (RuntimeError, OSError) as e:
        core.die(str(e))
    except KeyboardInterrupt:
        return 130


def machines_here():
    conf, _ = peers.read_config()
    return sorted(conf) + (["trunk"] if trunk_host() else [])


def _call(peer, method, path, body=None):
    try:
        code, obj = peer.call(method, path, body)
    except peers.PeerError as e:
        core.die(terminal.clean(e, line=True))
    if code != 200:
        core.die(f"{peer.name}: {terminal.clean(obj.get('error') or f'HTTP {code}', line=True)}")
    return obj


NEW_FLAGS = ("--tui", "--sdk", "--trust")


def take_new_flags(a):
    """`grovy new`'s own flags, which argparse leaves in claude_args when they come after NAME PATH (before any `--`):
    set on `a`; returns the claude arguments without them."""
    args = list(a.claude_args)
    head = args[:args.index("--")] if "--" in args else args
    for f in NEW_FLAGS:
        setattr(a, f[2:], getattr(a, f[2:], False) or f in head)
    return [x for x in head if x not in NEW_FLAGS] + args[len(head):]


def run(a):
    try:
        return _run(a)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130


def _run(a):
    """A COMMANDS command whose session is MACHINE:NAME."""
    machine, name = split(a.name)
    if not core.valid_name(name):
        core.die(f"bad session name {name!r}")
    kind, where = resolve(machine)
    if a.cmd == "rename":
        nm, new = split(a.new)
        if nm not in (None, machine):
            core.die(f"a session can't move between machines ({machine} -> {nm})")
        a.new = new
    if a.cmd == "new":
        a.claude_args = take_new_flags(a)
        if not a.path.startswith("/"):
            core.die(f"give the folder on {machine} as an absolute path (it is resolved there, not here)")
        if a.tui and a.sdk:
            core.die("--tui and --sdk are opposites: pick one")
    if kind == "trunk":
        argv = {"attach": ["attach", name], "logs": ["logs", name, "-n", str(getattr(a, "lines", 200))],
                "kill": ["kill", name], "forget": ["forget", name],
                "resume": ["resume", name, *(f for f in ("--fresh", "--trust") if getattr(a, f[2:], False))],
                "rename": ["rename", name, getattr(a, "new", "")],
                "new": ["new", *(f for f in NEW_FLAGS if getattr(a, f[2:], False)), name, getattr(a, "path", ""),
                        *getattr(a, "claude_args", [])]}[a.cmd]
        return on_trunk(where, argv, tty=a.cmd == "attach")
    peer = where
    q = f"/api/sessions/{name}"
    if a.cmd == "attach":
        try:
            return terminal.attach(peer, name)
        except (RuntimeError, OSError) as e:
            core.die(str(e))
    if a.cmd == "logs":   # the pane's text, cleaned of escape sequences (untrusted: it comes from another machine)
        text = str(_call(peer, "GET", f"{q}/screen?lines={int(a.lines)}").get("text", ""))
        sys.stdout.write(terminal.clean(text))
        return 0
    if a.cmd in ("kill", "forget"):
        _call(peer, "POST", f"{q}/{a.cmd}", {})
        tui.done(f"{'killed' if a.cmd == 'kill' else 'forgot'} {machine}:{name}")
        return 0
    if a.cmd == "resume":
        if a.fresh:
            core.die("--fresh works on the machine itself only (the API resumes the conversation)")
        if getattr(a, "trust", False):
            core.die("--trust works on the machine itself only: resume it there, or in the browser, which asks")
        tui.done(terminal.clean(_call(peer, "POST", f"{q}/resume", {}).get("ok") or f"resumed {machine}:{name}", line=True))
        return 0
    if a.cmd == "rename":
        new = a.new
        if not core.valid_name(new):
            core.die(f"bad session name {a.new!r}")
        _call(peer, "POST", f"{q}/rename", {"name": new})
        tui.done(f"renamed {machine}:{name} -> {machine}:{new}")
        return 0
    if a.cmd == "new":
        if [x for x in a.claude_args if x != "--"]:
            core.die("extra claude arguments work on the machine itself only")
        if a.trust:
            core.die("--trust works on the machine itself only (a folder must already be trusted there)")
        _call(peer, "POST", "/api/sessions", {"name": name, "path": a.path, **({"kind": "tui"} if a.tui else {"kind": "sdk"} if a.sdk else {})})
        tui.done(f"started {machine}:{name} in {a.path} on {machine}", f"  (grovy attach {machine}:{name})" if a.tui else "")
        return 0
    core.die(f"{a.cmd} doesn't work on another machine")


LS_TIMEOUT = 4   # seconds a graft gets to answer `grovy ls` (one that's asleep must not stall it)


def _read_all(r, deadline, limit):
    """A response body, but within an overall deadline: a graft trickling bytes can't hold `grovy ls`."""
    import time
    data = b""
    while len(data) <= limit:
        if time.monotonic() > deadline:
            raise TimeoutError("it took too long to answer")
        chunk = r.read1(65536) if hasattr(r, "read1") else r.read(65536)
        if not chunk:
            return data
        data += chunk
    raise ValueError("its answer is too long")


def elsewhere():
    """(every other machine's session as MACHINE:NAME, notes on the ones that couldn't be asked): a trunk's grafts,
    a graft's trunk. Bounded like grovy ls."""
    rows, notes = peer_lines()
    host = trunk_host()
    if host:
        r, n = trunk_lines(host)
        rows, notes = rows + r, notes + n
    return [r[0] for r in rows], notes


def find(name):
    """(MACHINE:NAME for each other machine that has a session NAME, notes)."""
    names, notes = elsewhere()
    return [n for n in names if split(n)[1] == name], notes


def trunk_lines(host, run=subprocess.run):
    """Rows for `grovy ls` on a graft: the trunk's own sessions as trunk:NAME, from `grovy ls --here` there over your
    usual ssh (BatchMode: never a password prompt in the middle of a list; LS_TIMEOUT or so in all)."""
    if not peers.HOST_RE.fullmatch(host) or host.startswith("-"):
        return [], [f"trunk: bad address {host!r} in the setup record"]
    script = FIND_GROVY.replace('exec "$g" ', '"$g" ls --here')
    try:
        r = run(["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={LS_TIMEOUT}", *peers.COMMAND_OPTS, "--", host,
                 "sh -c " + shlex.quote(script)], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                errors="replace", timeout=LS_TIMEOUT + 1)
    except (OSError, subprocess.SubprocessError) as e:
        return [], [f"trunk: {terminal.clean(e, line=True) or type(e).__name__} (grovy ls trunk)"]
    if r.returncode:
        err = terminal.clean(((r.stderr or "").strip().splitlines() or [""])[-1], line=True)
        return [], [f"trunk: couldn't list its sessions over ssh: {err[:200] or f'exit {r.returncode}'}"
                     " (grovy ls trunk logs in the usual way)"]
    rows = []
    for line in (r.stdout or "").splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2 or parts[0] == "NAME" or not core.valid_name(parts[0]):
            continue   # the header, "no sessions", or a graft's row (pc:NAME): only the trunk's own
        rows.append((f"trunk:{parts[0]}", terminal.clean(parts[1], line=True)[:12],
                     terminal.clean(parts[2] if len(parts) > 2 else "?", line=True)))
    return rows, []


def peer_lines(only=None):
    """Rows for `grovy ls` on a trunk: each graft's sessions, or why it can't be listed. The grafts are asked at
    once and given LS_TIMEOUT in all, the whole answer included; a graft still talking then is left behind (its
    thread is a daemon thread: Ctrl-C and the end of the command don't wait for it). What they say is cleaned
    before it is printed: it is untrusted."""
    import threading
    import time
    conf, problems = peers.read_config()
    notes = [f"peers.json: {terminal.clean(p, line=True)}" for p in problems]
    names = [n for n in sorted(conf) if only in (None, n)]
    deadline = time.monotonic() + LS_TIMEOUT
    got = {}

    def one(name):
        try:
            p = peers.Peer(name, conf[name], None)
            c, r = p.open("GET", "/api/sessions", timeout=LS_TIMEOUT)
            try:
                obj = json.loads(_read_all(r, deadline, peers.ANSWER_MAX))
            finally:
                c.close()
            if r.status != 200 or not isinstance(obj, dict) or not isinstance(obj.get("sessions"), list):
                err = obj.get("error") if isinstance(obj, dict) else None
                got[name] = ([], [f"{name}: {terminal.clean(err or f'HTTP {r.status}', line=True)}"])
                return
            got[name] = ([(f"{name}:{s['name']}", terminal.clean(s.get("state", "unknown"), line=True)[:12],
                           terminal.clean(s.get("cwd", "?"), line=True))
                          for s in obj["sessions"] if isinstance(s, dict) and core.valid_name(s.get("name"))], [])
        except Exception as e:   # whatever one graft does, the others' rows stay
            got[name] = ([], [f"{name}: {terminal.clean(e, line=True) or type(e).__name__}"])
    threads = [threading.Thread(target=one, args=(n,), daemon=True) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0, deadline - time.monotonic()) + 0.5)
    rows = []
    for n in names:
        r, nn = got.get(n, ([], [f"{n}: it took too long to answer"]))
        rows += r
        notes += nn
    return rows, notes


# ------------------------------------------------------------ grovy config: the break-glass way to a daemon's settings
TRUE, FALSE = ("on", "true", "yes", "1"), ("off", "false", "no", "0")


def parse_value(entry, text):
    """TEXT as the setting's type; dies with what is allowed. The daemon validates again."""
    t = entry["type"]
    if t == "bool":
        if text.lower() in TRUE + FALSE:
            return text.lower() in TRUE
        core.die(f"{entry['key']} is on or off")
    if t == "int":
        try:   # digits only: int() would also take "4_5" or " 45"
            v = int(text) if text.lstrip("-").isdigit() else None
        except ValueError:
            v = None
        if v is None or not entry["min"] <= v <= entry["max"]:
            core.die(f"{entry['key']} is a whole number from {entry['min']} to {entry['max']}")
        return v
    return text


def show_value(entry):
    v = entry.get("value")
    if v is None:
        return "(unusable)"
    if entry["type"] == "bool":
        return "on" if v else "off"
    return str(v) or "(default)"


def allowed(entry):
    t = entry["type"]
    if t == "bool":
        return "on|off"
    if t == "int":
        return f"{entry['min']}-{entry['max']}"
    ch = entry.get("choices")   # another machine's word: only the dict items of a list count, anything else is no choices
    names = [c.get("value") for c in ch if isinstance(c, dict) and c.get("value")] if isinstance(ch, list) else []
    return "any model name" if entry.get("free") else "|".join(map(str, names)) or "text"


def print_document(doc, where):
    c = lambda x: terminal.clean(x, line=True)   # noqa: E731  (another machine's words)
    rows = [(c(e["key"]), c(show_value(e)), c(allowed(e)), c(str(e.get("label", "")))) for e in doc["settings"]]
    w = [max(len(r[i]) for r in rows) for i in range(3)] if rows else [0, 0, 0]
    for r in rows:
        print(f"{r[0]:<{w[0]}}  {r[1]:<{w[1]}}  {r[2]:<{w[2]}}  {r[3]}")
    if not rows:
        print(f"{where} has no settings that can be changed here")
    ro = doc.get("readonly") or []
    if ro:
        print(f"\nread-only (`grovy setup` on {where} changes what it can):")
        for e in ro:
            if isinstance(e, dict):
                print(f"  {c(str(e.get('key')))}: {'yes' if e.get('value') else 'no'}  {c(str(e.get('label', '')))}")


def cmd_config(a):
    """`grovy config [MACHINE:] [KEY [VALUE]]`: this daemon's settings through its socket, a graft's through its link
    (a graft's `trunk:` over ssh). The daemon validates and logs the change, the same as the phone's."""
    args, machine = list(a.args), None
    if args and ":" in args[0]:   # `pc: KEY` or `pc:KEY`, as MACHINE:NAME elsewhere (keys have no colon)
        machine, _, key = args.pop(0).partition(":")
        args[:0] = [key] if key else []
    if len(args) > 2:
        core.die("usage: grovy config [MACHINE:] [KEY [VALUE]]")
    if machine is None:
        where = "this computer"

        def ask(body=None):
            try:
                r = client.sock_request({"type": "config", **({"body": body} if body else {})}, timeout=10)
            except (OSError, ValueError):
                core.die("the grovy daemon isn't running here (systemctl --user status grovy, or grovy serve)")
            if not isinstance(r, dict) or not isinstance(r.get("body"), dict):
                core.die("the grovy daemon didn't understand it (is it older than this grovy? restart it)")
            return r["code"], r["body"]
    else:
        kind, target = resolve(machine)
        if kind == "trunk":
            return on_trunk(target, ["config", *args])
        where = machine

        def ask(body=None):
            try:
                code, obj = target.call("POST" if body else "GET", "/api/config", body, {"X-Grovy": "1"})
            except peers.PeerError as e:
                core.die(terminal.clean(e, line=True))
            return code, obj
    code, doc = ask()
    if code != 200 or not isinstance(doc.get("settings"), list):
        core.die(f"{where}: " + terminal.clean(doc.get("error") or f"HTTP {code}", line=True))
    doc["settings"] = [e for e in doc["settings"] if isinstance(e, dict) and isinstance(e.get("key"), str)   # another
                       and isinstance(e.get("type"), str) and (e["type"] != "int" or   # machine's words: what is printed
                                                               (type(e.get("min")) is int and type(e.get("max")) is int))]
    if not args:
        print_document(doc, where)
        return 0
    entry = next((e for e in doc["settings"] if e["key"] == args[0]), None)
    if entry is None:
        ro = [e.get("key") for e in doc.get("readonly") or [] if isinstance(e, dict)]
        core.die(f"{args[0]!r} is " + ("read-only here" if args[0] in ro else "not a setting") +
                 f" on {where}; settings: {', '.join(terminal.clean(e['key'], line=True) for e in doc['settings']) or 'none'}")
    if len(args) == 1:
        print(terminal.clean(show_value(entry), line=True))
        return 0
    code, res = ask({"key": entry["key"], "value": parse_value(entry, args[1])})
    if code != 200:
        core.die(f"{where}: " + terminal.clean(res.get("error") or f"HTTP {code}", line=True))
    new = next((e for e in res.get("settings", []) if isinstance(e, dict) and e.get("key") == entry["key"]), entry)
    tui.done(f"{where}: {entry['key']} = {terminal.clean(show_value(new), line=True)}")
    return 0
