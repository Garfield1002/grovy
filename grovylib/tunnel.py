"""The peer side of peers: `grovy peer add/rm/ls/token/tunnel`, and the SSH reverse tunnel that keeps a peer's grovyd
reachable from the hub.

This runs on the peer (and the CLI), never in the daemon-side proxy: the hub-side half is `peers.py`. The two share
only `peers`'s config helpers (`read_config`/`write_config`/`check_entry`/…) and a couple of constants
(`peers.SOCK_MAX`, `peers.COMMAND_OPTS`, `peers.HOST_RE`), referenced from there so each lives in one place.
"""
import getpass
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time

from . import core, peers


# ------------------------------------------------------------------ command line
def _sock_request(msg):
    from . import client
    return client.sock_request(msg, timeout=3)


PEER_LOOK = {"online": ("●", "green"), "connecting": ("◌", "cyan"), "stale": ("▲", "yellow"), "offline": ("○", "dim")}


def cmd_ls(_):
    """The grafts in peers.json and how the daemon sees them: a table on a terminal, tab-separated otherwise."""
    from . import tui
    conf, problems = peers.read_config()
    live = {}
    try:
        live = {p["name"]: p for p in (_sock_request({"type": "peers"}) or {}).get("peers", [])}
    except (OSError, ValueError):
        tui.caution("(grovyd isn't running here: showing peers.json only)")
    fancy = tui.color_on(sys.stdout)
    if not conf:
        print(tui.paint("no peers", "dim") + f" ({tui.short(peers.config_path())})" if fancy else f"no peers ({peers.config_path()})")
    rows = []
    for name, e in sorted(conf.items()):
        st = live.get(name)
        ver = "" if not st or st.get("api") is None else (st.get("version") or ("older grovy" if st.get("api") == 0 else "untagged")) + (" (differs from this trunk)" if st.get("skew") else "")
        why = "" if st is None or st["state"] == "online" else (
            f"last seen {peers.ago(st.get('last_seen'))}" + (f": {st['error']}" if st.get("error") else ""))
        if not fancy:
            print(f"{name}\t{e['socket']}\t" + ("not loaded yet" if st is None else st["state"] + (", " + why if why else "")
                                                   + (", " + ver if ver else "")))
            continue
        look = PEER_LOOK.get(st["state"] if st else None, ("?", "dim"))
        rows.append([name, tui.short(e["socket"]), (f"{look[0]} {st['state'] if st else 'not loaded yet'}", *look[1:]),
                     (ver, "yellow" if st and st.get("skew") else "dim"), (why, "dim")])
    if rows:
        print("\n".join(tui.table(rows, header=["NAME", "SOCKET", "STATE", "VERSION", ""], shrink=(1, 4),
                                    cut_start=(1,))[0]))
    for p in problems:
        tui.caution("problem: " + p)
    return 1 if problems else 0


def read_token(name, stream=None):
    stream = stream or sys.stdin
    if stream.isatty():
        return getpass.getpass(f"{name}'s grovy token (on {name}, run `grovy peer token`): ").strip()
    return stream.readline().strip()


def cmd_add(a):
    if not peers.valid_peer(a.name):
        core.die("machine name: lowercase letters, digits, - and _ (at most 16), e.g. pc")
    sock = a.socket or peers.default_socket(a.name)
    tok = read_token(a.name)   # never on the command line: other users of this machine could read it in `ps`
    entry, why = peers.check_entry(a.name, {"socket": sock, "token": tok, "tls": bool(a.tls)})
    if not entry:
        core.die(why)
    conf, problems = peers.read_config()
    if problems and any("readable by others" in p for p in problems):
        core.die(problems[0])
    for p in problems:
        print(f"dropping an unusable entry: {p}", file=sys.stderr)
    conf[a.name] = entry
    peers.write_config(conf)
    print(f"added {a.name}: the hub reaches it through {sock}\n"
          f"On {a.name}, run: grovy peer tunnel <this machine's ssh name> --name {a.name}"
          + ("" if sock == peers.default_socket(a.name) else f" --remote-socket {sock}"))
    print("grovyd picks the change up within 10 seconds.")
    return 0


def cmd_rm(a):
    conf, _ = peers.read_config()
    if a.name not in conf:
        core.die(f"no peer named {a.name!r}")
    del conf[a.name]
    peers.write_config(conf)
    print(f"removed {a.name}")
    return 0


def cmd_token(_):
    """On the peer: print this grovy's login token, for `grovy peer add` on the hub."""
    tok = core.load_token()
    if not tok:
        core.die("no token yet: start grovy (grovy serve, or grovy setup) first")
    print(tok)
    return 0


# -- the tunnel (run on the peer)
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
TUNNEL_OPTS = ["-N", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
               "-o", "StreamLocalBindMask=0177"]
# What the tunnel leaves out of your ssh settings for the hub. Forwards: with ExitOnForwardFailure one that fails ends
# the tunnel (ClearAllForwardings would drop the tunnel's own -R too), and a service has no business forwarding your
# agent or ports. Connection sharing: it would ride an existing login instead of the tunnel key. A session, a tty or a
# command: the tunnel has none (-N). Host: the file has no Host blocks, everything in it applies.
TUNNEL_DROP = {"host", "localforward", "remoteforward", "dynamicforward", "forwardagent", "forwardx11",
               "forwardx11trusted", "forwardx11timeout", "exitonforwardfailure", "clearallforwardings", "controlmaster",
               "controlpath", "controlpersist", "remotecommand", "requesttty", "sessiontype", "stdinnull",
               "forkafterauthentication", "permitlocalcommand", "localcommand", "tunnel", "tunneldevice", "proxyjump"}


def prepare_script(name, remote=None):
    """The shell script run on the hub before each connect: make the socket's folder, remove a stale socket (sshd
    won't bind over one unless it has StreamLocalBindUnlink yes), and print the socket's absolute path."""
    if remote is None:
        return ('d="${XDG_STATE_HOME:-$HOME/.local/state}/grovy/peers" && mkdir -p "$d" && chmod 700 "$d" && '
                f's="$d/{name}.sock" && rm -f "$s" && printf "%s\\n" "$s"')
    if remote.startswith("~/"):
        path = '"$HOME"/' + shlex.quote(remote[2:])
    else:
        path = shlex.quote(remote)
    return f's={path} && mkdir -p "$(dirname "$s")" && rm -f "$s" && printf "%s\\n" "$s"'


def _key_opts(identity):
    """ssh options to log in with this key only (grovy setup's dedicated tunnel key), not the agent's others."""
    return ["-i", identity, "-o", "IdentitiesOnly=yes"] if identity else []


def prepare_argv(host, name, remote=None, ssh="ssh", identity=None):
    # The remote login shell parses the command line: one sh -c with the script quoted, the same in sh, bash and zsh.
    # A key restricted by grovy setup runs its forced command instead, which does the same for its one socket.
    return [ssh, *SSH_OPTS, *peers.COMMAND_OPTS, *_key_opts(identity), "--", host,
            "sh -c " + shlex.quote(prepare_script(name, remote))]


def tunnel_argv(host, sock, port, ssh="ssh", local="127.0.0.1", identity=None, config=None):
    # 127.0.0.1, not "localhost" (which may resolve to ::1 first, where grovy doesn't listen by default)
    return [ssh, *(["-F", config] if config else []), *SSH_OPTS, *_key_opts(identity), *TUNNEL_OPTS,
            "-R", f"{sock}:{local}:{port}", "--", host]


def jump_command(ssh, jump):
    """A ProxyCommand doing what ProxyJump JUMP does, but with your usual config for the jump hosts (ProxyJump would
    hand them the tunnel's -F file, whose settings are the hub's)."""
    hops = jump.split(",")
    last = hops[-1]
    if ":" in last.rsplit("]", 1)[-1]:   # user@host:port isn't a destination; the ssh:// form is
        last = "ssh://" + last
    argv = [ssh, *peers.COMMAND_OPTS, *(["-J", ",".join(hops[:-1])] if len(hops) > 1 else []), "-W", "[%h]:%p", "--", last]
    return " ".join(a if a == "[%h]:%p" else shlex.quote(a) for a in argv)


def tunnel_config(host, ssh="ssh", identity=None, run=subprocess.run):
    """Your ssh settings for host (`ssh -G`: HostName, User, Port, ProxyCommand, known hosts, Match blocks resolved)
    as a config file, less TUNNEL_DROP (and your keys when the tunnel has its own). None if ssh -G fails: the tunnel
    then reads your config as it is."""
    try:
        r = run([ssh, "-G", "--", host], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode or not (r.stdout or "").strip():
        return None
    drop = TUNNEL_DROP | ({"identityfile"} if identity else set())
    lines, jump, proxy = [], None, False
    for line in r.stdout.splitlines():
        key, _, value = line.strip().partition(" ")
        key = key.lower()
        if key == "proxyjump" and value.strip().lower() != "none":
            jump = value.strip()
        if not key or key in drop:
            continue
        proxy = proxy or key == "proxycommand"
        lines.append(line.strip())
    if jump and not proxy:
        lines.append("proxycommand " + jump_command(ssh, jump))
    return "\n".join(lines) + "\n"


def check_remote_socket(path):
    if not path or not path.startswith("/") or len(path.encode()) > peers.SOCK_MAX or re.search(r"[\s:]", path):
        return f"the hub's socket path {path!r} won't do: it must be absolute, at most {peers.SOCK_MAX} bytes, " \
               "with no spaces or ':' (pick a shorter one with --remote-socket)"
    return None


def run_tunnel(host, name, port, remote=None, ssh="ssh", run=subprocess.run, popen=subprocess.Popen,
               sleep=time.sleep, clock=time.monotonic, rounds=None, out=sys.stderr, local="127.0.0.1", prepare=True,
               identity=None, config=tunnel_config):
    """Keep the reverse tunnel up: prepare, connect, wait for ssh to end, back off, repeat (forever unless rounds).
    prepare=False skips the remote shell (for a key restricted to forwarding): remote is then the absolute path, and
    a stale socket is the hub's sshd's business (StreamLocalBindUnlink yes)."""
    def say(msg):
        print(f"grovy peer tunnel: {msg}", file=out, flush=True)
    delay, n = 2, 0
    while rounds is None or n < rounds:
        n += 1
        start = clock()
        try:
            if prepare:
                r = run(prepare_argv(host, name, remote, ssh, identity), capture_output=True, text=True, timeout=60,
                        stdin=subprocess.DEVNULL)
                lines = (r.stdout or "").strip().splitlines()
            else:
                r, lines = None, [remote or ""]
            if r is not None and r.returncode:
                err = (r.stderr or "").strip()[-300:]
                say(f"couldn't prepare the socket on {host}: {err or f'ssh exit {r.returncode}'}" +
                    ("" if err else " (a key restricted to forwarding? then use --no-prepare --remote-socket PATH)"))
            elif not lines or check_remote_socket(lines[-1]):
                say(check_remote_socket(lines[-1] if lines else ""))
                return 2
            else:
                sock = lines[-1]
                say(f"forwarding {host}:{sock} -> {local}:{port}")
                text, path = config(host, ssh, identity), None
                try:
                    if text:
                        fd, path = tempfile.mkstemp(prefix="grovy-tunnel-", suffix=".conf")
                        with os.fdopen(fd, "w") as f:
                            f.write(text)
                    p = popen(tunnel_argv(host, sock, port, ssh, local, identity, path), stdin=subprocess.DEVNULL)
                    try:
                        code = p.wait()
                    except KeyboardInterrupt:
                        p.terminate()
                        raise
                finally:
                    if path:
                        os.unlink(path)
                say(f"ssh ended (exit {code})")
        except (OSError, subprocess.SubprocessError) as e:
            say(f"ssh failed: {e}")
        if clock() - start > 60:
            delay = 2
        if rounds is not None and n >= rounds:
            break
        say(f"reconnecting in {delay}s")
        sleep(delay)
        delay = min(delay * 2, 60)
    return 0


def cmd_tunnel(a):
    if not peers.HOST_RE.fullmatch(a.host) or a.host.startswith("-"):
        core.die(f"bad host {a.host!r}")
    if not peers.valid_peer(a.name):
        core.die("--name: lowercase letters, digits, - and _ (at most 16), e.g. pc")
    rs = a.remote_socket
    if rs is not None and (not rs.startswith(("/", "~/")) or re.search(r"[\s:]", rs)):
        core.die("--remote-socket: an absolute path (or ~/...), with no spaces or ':'")
    if a.no_prepare and (rs is None or check_remote_socket(rs)):
        core.die("--no-prepare needs --remote-socket with the socket's absolute path on the hub (no ~: no remote "
                 "shell expands it), e.g. --remote-socket /home/you/.local/state/grovy/peers/pc.sock")
    if a.identity and not os.path.isfile(os.path.expanduser(a.identity)):
        core.die(f"--identity: no key file {a.identity!r}")
    if not re.fullmatch(r"[0-9a-fA-F.:]{2,45}|localhost", a.local_host):
        core.die("--local-host: an IP address (where this machine's grovy listens)")
    try:
        socket.create_connection((a.local_host, a.port), timeout=2).close()
    except OSError:
        print(f"grovy peer tunnel: warning: nothing answers on {a.local_host}:{a.port} yet (is grovy serving here?)",
              file=sys.stderr)
    try:
        return run_tunnel(a.host, a.name, a.port, a.remote_socket, local=a.local_host, prepare=not a.no_prepare,
                          identity=os.path.expanduser(a.identity) if a.identity else None)
    except KeyboardInterrupt:
        return 0


def add_parser(sub):
    s = sub.add_parser("peer", help="show another machine's sessions here (hub), or connect this one to a hub")
    ps = s.add_subparsers(dest="op", required=True)
    x = ps.add_parser("add", help="(hub) add or update a peer; reads its token from stdin")
    x.add_argument("name"), x.add_argument("--socket", help="default: ~/.local/state/grovy/peers/NAME.sock")
    x.add_argument("--tls", action="store_true", help="the peer's grovyd serves HTTPS")
    x.set_defaults(fn=cmd_add)
    x = ps.add_parser("rm", help="(hub) remove a peer")
    x.add_argument("name")
    x.set_defaults(fn=cmd_rm)
    ps.add_parser("ls", help="(hub) list peers and whether they are online").set_defaults(fn=cmd_ls)
    ps.add_parser("token", help="(peer) print this grovy's token, for `grovy peer add` on the hub") \
        .set_defaults(fn=cmd_token)
    x = ps.add_parser("tunnel", help="(peer) keep an SSH reverse tunnel to the hub up (runs until stopped)")
    x.add_argument("host", help="the hub, as ssh knows it (user@host or a ~/.ssh/config name)")
    x.add_argument("--name", default="pc", help="this machine's name on the hub (default: pc)")
    x.add_argument("--remote-socket", help="socket path on the hub (default: ~/.local/state/grovy/peers/NAME.sock)")
    x.add_argument("--port", type=int, default=core.env_int("PORT", 7333), help="this machine's grovy port")
    x.add_argument("--local-host", default="127.0.0.1", help="the address this machine's grovy listens on")
    x.add_argument("--identity", help="log in with this ssh key only (grovy setup uses ~/.ssh/grovy_tunnel)")
    x.add_argument("--no-prepare", action="store_true",
                   help="run no command on the hub, only the forward (for a key restricted to forwarding); "
                        "needs --remote-socket ABSOLUTE-PATH, its folder made once by hand")
    x.set_defaults(fn=cmd_tunnel)
