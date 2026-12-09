"""Tab completion for bash: `grovy completion bash` prints a small function that asks `grovy __complete LINE` what
fits at the cursor, so it follows the CLI as it changes. Commands and options come from cli.build_parser() itself;
grovy's commands (`grovy session <TAB>`, `grovy call ses<TAB>`, `grovy help <TAB>`, `grovy watch <TAB>`) from the
list grovyd writes to $STATE/hint.json (never asked of the daemon); a command's options, enum values and domain
values (transfers, servers, rules, processes...) from grovyd itself, within DAEMON_TIMEOUT (nothing when it's down); session names from this computer (registry and daemon), other machines' ones as last seen (a cache that
`grovy ls` and a background refresh keep up to date: a tab never waits for the network) and, after `pc:` or
`trunk:`, from that machine itself (bounded);
a path argument gets nothing back, and bash then completes file names."""
import argparse
import json
import os
import shlex
import subprocess
import sys
import time

from . import core

MARK = "# grovy tab completion for bash"
SCRIPT = MARK + r""" (grovy completion bash). It asks grovy what fits, so it never goes stale.
_grovy() {
    local IFS=$'\n'
    COMPREPLY=($(GROVY_WORDBREAKS="$COMP_WORDBREAKS" "${COMP_WORDS[0]}" __complete "${COMP_LINE:0:COMP_POINT}" \
        2>/dev/null))
    if [[ ${#COMPREPLY[@]} -eq 1 && ${COMPREPLY[0]} == *: ]]; then
        compopt -o nospace   # pc: is half a name
    fi
}
complete -o default -F _grovy grovy
"""
HIDDEN = {"hook", "statusline"}   # called by Claude Code, not by you
SESSION_ARGS = {("attach", "name"), ("kill", "name"), ("forget", "name"), ("resume", "name"), ("logs", "name"),
                ("rename", "name")}
PEER_TIMEOUT = 1.5
CACHE_AGE = 30   # seconds: other machines' names are asked again in the background after this


def path():
    """Where bash-completion looks for grovy's completion when you first press tab after `grovy`."""
    base = os.environ.get("BASH_COMPLETION_USER_DIR") or os.path.join(
        os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "bash-completion")
    return os.path.join(base, "completions", "grovy")


def bash_completion_installed():
    return any(os.path.exists(p) for p in ("/usr/share/bash-completion/bash_completion", "/etc/bash_completion",
                                           "/opt/homebrew/etc/profile.d/bash_completion.sh",
                                           "/usr/local/etc/profile.d/bash_completion.sh"))


def split(line):
    """The words before the cursor, the last being the one under it ("" after a space)."""
    for extra in ("", '"', "'"):   # an unfinished quote
        try:
            words = shlex.split(line + extra)
            break
        except ValueError:
            continue
    else:
        words = line.split()
    if not line or line[-1].isspace():
        words.append("")
    return words


def machines():
    """{name: 'peer'|'trunk'} that can go before ':' here."""
    from . import peers, remote
    try:
        conf, _ = peers.read_config()
    except Exception:
        conf = {}
    out = {n: "peer" for n in conf}
    try:
        if remote.trunk_host():
            out["trunk"] = "trunk"
    except Exception:
        pass
    return out


def local_sessions():
    from . import client, sessions
    names = set()
    try:
        names |= set(sessions.registry())
    except Exception:
        pass
    try:
        names |= set((client.sock_request({"type": "status"}, timeout=0.5) or {}).get("sessions", {}))
    except (OSError, ValueError):
        pass
    return sorted(n for n in names if core.valid_name(n))


def cache_path():
    return os.path.join(core.state_dir(), "completion-names.json")


def remember(names):
    try:
        core.atomic_write_json(cache_path(), {"at": time.time(), "names": [n for n in names if isinstance(n, str)]})
    except OSError:
        pass


def other_names():
    """Other machines' sessions (MACHINE:NAME) as last seen: a tab never waits for the network. When they are older
    than CACHE_AGE, a detached `grovy __complete --refresh` asks again for the next tab."""
    try:
        with open(cache_path()) as f:
            c = json.load(f)
        names, at = [n for n in c.get("names", []) if isinstance(n, str)], float(c.get("at", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        names, at = [], 0
    if time.time() - at > CACHE_AGE and machines():
        remember(names)   # marks it fresh at once: the tabs that follow don't start more refreshes
        try:
            subprocess.Popen([sys.executable, os.path.join(core.HERE, "grovy"), "__complete", "--refresh"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError:
            pass
    return names


def refresh():
    from . import remote
    names, _ = remote.elsewhere()
    remember(names)
    return 0


def session_names(cur):
    where = machines()
    if ":" in cur:
        m = cur.partition(":")[0]
        from . import remote
        if where.get(m) == "trunk":
            return [r[0] for r in remote.trunk_lines(remote.trunk_host())[0]]
        if where.get(m) != "peer":
            return []
        old = remote.LS_TIMEOUT
        remote.LS_TIMEOUT = PEER_TIMEOUT
        try:
            rows, _ = remote.peer_lines(m)
        finally:
            remote.LS_TIMEOUT = old
        return [r[0] for r in rows]
    here = local_sessions()
    plain = [n.partition(":")[2] for n in other_names()]
    # another machine's name alone works when it's on one machine only and not here (cli.here, remote.find)
    plain = sorted({n for n in plain if plain.count(n) == 1 and n not in here and core.valid_name(n)})
    return here + plain + [m + ":" for m in sorted(where)]


HINT_MAX = 256 * 1024


def command_names():
    """grovy's commands (noun.verb), as grovyd last wrote them to $STATE/hint.json once its plugins loaded: a tab
    never asks the daemon. [] when it hasn't (or is older)."""
    try:
        with open(os.path.join(core.state_dir(), "hint.json"), "rb") as f:
            data = json.loads(f.read(HINT_MAX).decode("utf-8"))
        names = data.get("commands") if isinstance(data, dict) else None
    except (OSError, ValueError, RecursionError):
        return []
    return sorted(n for n in names if isinstance(n, str) and "." in n) if isinstance(names, list) else []


def next_words(path):
    """The words that can follow `grovy PATH...` as a command (`grovy session` -> stop, list, ...), from
    command_names(): [] when PATH is a whole command already, or none."""
    n = len(path)
    return sorted({parts[n] for parts in (c.split(".") for c in command_names())
                   if len(parts) > n and parts[:n] == path})


DAEMON_TIMEOUT = 0.5   # a tab asks grovyd for a command's arguments and a domain type's values: never longer
WATCH_OPTS = {"--count": True, "--min": True, "--timeout": True, "--handle": True, "--map": True, "--filter": True,
              "--every": True, "--spec": True, "--machine": True, "--json": False}   # (True: takes a value)
CLI_OPTS = {"--json": False, "--timeout": True, "--machine": True}


def _describe(name, machine):
    """command.get from grovyd, or None (it isn't up, or doesn't answer in DAEMON_TIMEOUT)."""
    from . import cmdclient
    try:
        got = cmdclient.request({"name": "command.get", "args": {"name": name},
                                 **({"machine": machine} if machine else {})}, timeout=DAEMON_TIMEOUT).get("result")
    except Exception:
        return None
    return got if isinstance(got, dict) else None


def _values(desc, field, cur, machine):
    """What can be typed for one of a command's arguments: an enum's values, a domain type's (grovyd's completion:
    sessions, transfers, HTTP servers, rules, processes...), nothing for a path (bash completes file names)."""
    from . import cmdclient
    props = (desc.get("args") or {}).get("properties") or {}
    sch = props.get(field) if isinstance(props.get(field), dict) else {}
    ref = sch.get("$ref")
    if ref in ("grovy:path", "grovy:entry", "grovy:tree"):
        return []
    if ref == "grovy:session":
        return session_names(cur)
    if ref:
        return [c for c in cmdclient.complete(ref, cur, timeout=DAEMON_TIMEOUT, machine=machine) if isinstance(c, str)]
    if isinstance(sch.get("enum"), list):
        return [e for e in sch["enum"] if isinstance(e, str)]
    if sch.get("type") == "boolean":
        return ["true", "false"]
    return []


def command_candidates(words, cur, extra=None):
    """`grovy NOUN VERB [args]` (or `grovy watch …`): its next word, then its options (`--field`), an option's or a
    positional's values. Its arguments come from grovyd (`command.get`); with grovyd down, a session command's
    session as before. `extra`: the frontend's own options ({--opt: takes a value})."""
    extra = dict(CLI_OPTS, **(extra or {}))
    if words and words[-1] == "--machine":
        return sorted(machines())
    machine, path, rest, i = None, [], [], 0
    while i < len(words):   # the command's words first (no option between them), then its arguments
        w = words[i]
        if w.startswith("--") and "=" not in w and extra.get(w):
            if w == "--machine" and i + 1 < len(words):
                machine = words[i + 1]
            i += 2
            continue
        if not rest and not w.startswith("-") and next_words(path + [w]) + ([w] if ".".join(path + [w]) in
                                                                          command_names() else []):
            path.append(w)
        else:
            rest.append(w)
        i += 1
    after = next_words(path)
    name = ".".join(path)
    if not rest and (after or not path) and not cur.startswith("-"):
        return after
    if name not in command_names():
        return []
    desc = _describe(name, machine)
    if desc is None:
        if path[0] == "session" and name not in ("session.new", "session.list"):
            return session_names(cur) if not rest else []   # grovy session stop <TAB>: its session comes first
        return []
    props = (desc.get("args") or {}).get("properties") or {}
    if cur.startswith("-"):
        return ["--" + k for k in props] + list(extra)
    if rest and rest[-1].startswith("--") and "=" not in rest[-1]:
        field = rest[-1][2:].replace("-", "_")
        sch = props.get(field) if isinstance(props.get(field), dict) else {}
        if field in props and sch.get("type") != "boolean":
            return _values(desc, field, cur, machine)
    taken, n, j = set(), 0, 0
    while j < len(rest):   # which positional is next: the words that aren't options or an option's value
        w = rest[j]
        if w.startswith("--"):
            f = w[2:].split("=", 1)[0].replace("-", "_")
            taken.add(f)
            sch = props.get(f) if isinstance(props.get(f), dict) else {}
            if "=" not in w and f in props and sch.get("type") != "boolean":
                j += 1
        else:
            n += 1
        j += 1
    pos = [p for p in desc.get("positional") or [] if p not in taken]
    return _values(desc, pos[n], cur, machine) if n < len(pos) else []


def candidates(parser, words):
    cur, done = words[-1], words[:-1]
    top_choices = next(a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    if done[:1] == ["watch"] and "watch" not in top_choices:   # `grovy watch NOUN VERB ...`: a read command's
        if cur.startswith("-") and len(done) == 1:
            return list(WATCH_OPTS)
        got = command_candidates(done[1:], cur, WATCH_OPTS)
        return got
    if done and done[0] not in top_choices and not done[0].startswith("-"):   # `grovy NOUN VERB ...`: a command
        return command_candidates(done, cur)
    p, cmds, pos, i = parser, [], 0, 0
    while i < len(done):
        w = done[i]
        i += 1
        if w.startswith("-") and len(w) > 1:
            act = p._option_string_actions.get(w.partition("=")[0])
            if act is not None and act.nargs is None and "=" not in w:
                i += 1   # its value
            continue
        pos_actions = [a for a in p._actions if not a.option_strings]
        if pos >= len(pos_actions):
            continue
        a = pos_actions[pos]
        if isinstance(a, argparse._SubParsersAction):
            if w not in a.choices:
                return []
            p, pos = a.choices[w], 0
            cmds.append(w)
        elif a.nargs == argparse.REMAINDER:
            return []   # someone else's arguments (claude's, a plugin's)
        elif a.nargs not in ("*", "+"):
            pos += 1
    if done and done[-1].startswith("-") and "=" not in done[-1]:
        act = p._option_string_actions.get(done[-1])
        if act is not None and act.nargs is None:
            return [str(c) for c in act.choices or ()]
    if cur.startswith("-"):
        return sorted({o for a in p._actions for o in a.option_strings if a.help != argparse.SUPPRESS})
    pos_actions = [a for a in p._actions if not a.option_strings]
    if pos >= len(pos_actions):
        return []
    a = pos_actions[pos]
    if isinstance(a, argparse._SubParsersAction):   # (and a command's next word: `grovy page get`, `grovy session`)
        return [c for c in a.choices if c not in HIDDEN] + [w for w in next_words(cmds) if w not in a.choices]
    if a.choices:
        return [str(c) for c in a.choices]
    top = cmds[0] if cmds else None
    if top == "call" and a.dest == "name":
        return command_names()
    if top == "help" and a.dest == "what":
        from . import helptopics
        return sorted(set(helptopics.TOPICS) | set(next_words([]))) + ([c for c in command_names()]
                                                                       if "." in cur else [])
    if (top, a.dest) in SESSION_ARGS:
        return session_names(cur)
    if top in ("ls", "shell") and a.dest == "machine":
        return sorted(machines())
    if top == "new" and a.dest == "name":
        return [m + ":" for m in sorted(machines()) if machines()[m] == "peer"] if cur else []
    if cmds[:2] == ["peer", "rm"]:
        return [m for m, k in machines().items() if k == "peer"]
    return []   # a path, a new name, free text: bash completes file names


def complete(argv):
    """`grovy __complete LINE`: print what fits at the end of LINE, one per line."""
    from . import cli
    if argv == ["--refresh"]:
        return refresh()
    words = split(argv[0] if argv else "")
    if len(words) < 2:
        return 0
    cur = words[-1]
    try:
        out = [c for c in candidates(cli.build_parser(), words[1:]) if c.startswith(cur)]
    except Exception:
        return 0   # never a traceback in the middle of your command line
    if ":" in cur and ":" in os.environ.get("GROVY_WORDBREAKS", ":"):
        cut = cur.rindex(":") + 1   # bash replaces only what follows the last ':'
        out = [c[cut:] for c in out]
    sys.stdout.write("".join(c + "\n" for c in out))
    return 0


def cmd_completion(a):
    sys.stdout.write(SCRIPT)
    return 0


def add_parser(sub):
    s = sub.add_parser("completion", help="print the tab completion for your shell: grovy completion bash "
                       "(grovy setup installs it)")
    s.add_argument("shell", choices=("bash",))
    s.set_defaults(fn=cmd_completion)
