"""The session registry (sessions.json) and starting, resuming, renaming and stopping sessions."""
import fcntl
import json
import os
import shutil
import time
from contextlib import contextmanager

from . import accounts, claude, client, core, projects, tmuxctl


# sessions.json: {name: {name, cwd, created, claude_session_id}}; shared by CLI, hook and daemon,
# so every read-modify-write happens under an flock.

def registry_path():
    return os.path.join(core.state_dir(), "sessions.json")


@contextmanager
def registry_locked():
    lock = os.open(os.path.join(core.state_dir(), "sessions.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reg = core.read_json(registry_path(), {})
        if not isinstance(reg, dict):
            reg = {}
        before = json.dumps(reg, sort_keys=True)
        yield reg
        if json.dumps(reg, sort_keys=True) != before:
            core.atomic_write_json(registry_path(), reg)
    finally:
        os.close(lock)


def registry():
    reg = core.read_json(registry_path(), {})
    return reg if isinstance(reg, dict) else {}


def registry_readable():
    """False if sessions.json exists but can't be read as a registry: `registry()` then answers {}, which must not be
    taken for "every session was forgotten"."""
    try:
        with open(registry_path()) as f:
            return isinstance(json.load(f), dict)
    except FileNotFoundError:
        return True
    except (ValueError, OSError):
        return False


def kind_of(entry):
    """"tui" (Claude Code's terminal UI in tmux) or "sdk" (the headless runner, grovylib/sdkrun.py) of a registry
    entry; entries from before there were two kinds have no key and are "tui"."""
    return "sdk" if isinstance(entry, dict) and entry.get("kind") == "sdk" else "tui"


FROM_ENV = object()


def start_session(name, cwd, extra_args=(), kind="tui", profile=None, config_dir=FROM_ENV):
    """Create the tmux session running claude (kind "tui") or its SDK runner (kind "sdk": `grovy sdk-run`, which
    starts claude headless and drives it over its stream protocol). Returns pane id. Never touches other sessions.
    profile: a Claude account (accounts.py). Without one, config_dir is the CLAUDE_CONFIG_DIR it runs with (None: none,
    Claude's default; by default this process's own). Either is recorded, so a resume finds the conversation again."""
    if not core.valid_name(name):
        raise ValueError(f"invalid session name {name!r} (use letters, digits, - and _, max 32)")
    cwd = os.path.realpath(os.path.expanduser(cwd))
    if not os.path.isdir(cwd):
        raise ValueError(f"not a directory: {cwd}")
    if tmuxctl.tmux("has-session", "-t", "=" + tmuxctl.tmux_name(name), check=False).returncode == 0:
        raise ValueError(f"tmux session {tmuxctl.tmux_name(name)!r} already exists")
    reg = registry()
    if name not in reg and name_in_use(reg, name):
        raise ValueError(f"{name!r} is the old name of {canonical_name(reg, name)!r}; pick another name")
    if not shutil.which(claude.claude_cmd()):
        raise ValueError(f"{claude.claude_cmd()!r} not found on PATH (set GROVY_CLAUDE)")
    if kind not in ("tui", "sdk"):
        raise ValueError(f"unknown session kind {kind!r}")
    if profile is not None:
        config_dir = accounts.directory(profile)
    elif config_dir is FROM_ENV:
        config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or None
    settings = claude.hook_settings(name, kind=kind)
    # Before the launch: if grovy's code changes meanwhile, the session is offered an Update it may not need, rather than
    # recorded as running code it never loaded. (And nothing that can fail belongs between the launch and the registry.)
    config = claude.session_fingerprint(name, kind)
    # The ⚙ → Model default is added here, not remembered in the registry's args: a resume or Update then starts with
    # whatever it is at that moment. A session's own --model (picked in New session) is remembered and wins.
    if kind == "sdk":   # the runner builds claude's command line itself (and the same --model rule); see sdkrun.claude_argv
        argv = [*claude.grovy_cmd(), "sdk-run", name, "--", *extra_args]
    else:
        argv = [claude.claude_cmd(), "--settings", settings, *claude.model_args(extra_args), *extra_args]
    # Multiple trailing args => tmux execs them directly, no shell, so paths/names are never interpolated.
    r = tmuxctl.tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", tmuxctl.tmux_name(name), "-c", cwd,
                     "-x", "200", "-y", "50", "-e", f"GROVY_SESSION={name}",
                     "-e", f"GROVY_STATE_DIR={core.state_dir()}",
                     "-e", f"GROVY_PERMISSION_TIMEOUT={core.PERMISSION_TIMEOUT}",
                     "-e", f"PYTHONPATH={claude.session_pythonpath()}",
                     *(["-e", f"GROVY_WIDGETS={core.env('WIDGETS')}"] if core.env("WIDGETS") is not None else []),
                     *(["-e", f"GROVY_HOME={core.home_env()}"] if core.home_env() else []),
                     *(["-e", f"CLAUDE_CONFIG_DIR={config_dir}"] if config_dir else []),   # never ~/.claude for "default": see accounts.py
                     "--", *accounts.env_prefix(profile, config_dir), *argv)
    pane = r.stdout.strip()
    try:
        tmuxctl.tmux("set-option", "-t", "=" + tmuxctl.tmux_name(name) + ":", "@grovy_state", core.state_dir())
        tmuxctl.tmux("set-option", "-t", "=" + tmuxctl.tmux_name(name) + ":", "@grovy", name)
    except RuntimeError:
        # The command can exit within milliseconds (a bad flag, an unresolved --resume id, or a
        # GROVY_CLAUDE wrapper that fails its own setup), taking the tmux session with it before we
        # tag it. tmux then fails set-option with "no such session". That's not a tmux fault: let
        # check_started() report the real "claude exited immediately". Only a tagging failure on a
        # still-live session is a genuine error worth raising.
        if tmuxctl.tmux("has-session", "-t", "=" + tmuxctl.tmux_name(name), check=False).returncode == 0:
            raise
    with registry_locked() as reg:
        prev = reg.get(name, {})
        args = list(extra_args)
        args = [a for a in claude.split_resume(args)[0] if a != "--fork-session"]   # the session's own flags (e.g. permission mode), not which conversation
        reg[name] = {"name": name, "cwd": cwd, "created": prev.get("created", time.time()),
                     "started": time.time(), "claude_session_id": prev.get("claude_session_id"),
                     "config": config,
                     **({"kind": "sdk"} if kind == "sdk" else {}),
                     **({"profile": profile} if profile else {"config_dir": config_dir}),
                     "args": args if args or "args" not in prev else prev["args"]}
    client.notify_daemon({"type": "refresh"})
    return pane


class Untrusted(str):
    """Why a session isn't started: the Claude it would run doesn't trust the folder. `folder` is what a yes trusts."""
    folder = ""


def untrusted(path, home, who):
    """An Untrusted for starting in `path` with that home, or None when it is trusted."""
    if projects.folder_trusted(path, home):
        return None
    root = projects.trust_root(path)
    inside = f" (the repository {path} is in)" if root != os.path.realpath(path) else ""
    why = Untrusted(f"{who} doesn't trust {root} yet{inside}. Trusted, Claude runs its hooks and MCP servers.")
    why.folder = root
    return why


def who(profile):
    return f"The Claude account {profile!r}" if profile else "The default Claude account"


def resume_home(entry):
    """The home a session resumes with: the one it had, whatever this process's is. ValueError: its account is gone."""
    if entry.get("profile"):
        accounts.directory(entry["profile"])
    home = accounts.entry_home(entry)
    return (accounts.default_dir() or "") if home is None else home   # (None: from before it was recorded)


def resume_refused(entry):
    """Why a resume must ask first, or None. Headless claude has no trust dialog, so an SDK session's folder is checked at
    every start: the trust, or the account, may be another one by now."""
    if kind_of(entry) != "sdk" or not os.path.isdir(entry.get("cwd") or ""):   # (no folder: start_session says so)
        return None
    return untrusted(entry["cwd"], resume_home(entry), who(entry.get("profile")))


def transcript_exists(sid, base=None):
    """Claude only saves a conversation after its first message; --resume on an unsaved id exits at once."""
    import glob
    base = base or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return bool(glob.glob(os.path.join(glob.escape(base), "projects", "*", glob.escape(sid) + ".jsonl")))


def check_started(name, cwd, extra_args, wait=2.0, kind="tui"):
    """claude errors (bad flag, unknown conversation...) kill the tmux session and its message with it."""
    time.sleep(wait)
    if not tmuxctl.tmux_alive(name):
        cmd = " ".join(claude._shquote(a) for a in [claude.claude_cmd(), *claude.model_args(extra_args), *extra_args])
        if kind == "sdk":   # the runner prints claude's own error to the pane, which is gone: run it again by hand
            cmd = " ".join(claude._shquote(a) for a in claude.grovy_cmd() + ["sdk-run", name, "--", *extra_args])
        profile = (registry().get(name) or {}).get("profile")
        if profile:
            cmd = " ".join(claude._shquote(a) for a in [*accounts.env_prefix(profile),
                                                        "CLAUDE_CONFIG_DIR=" + accounts.directory(profile)]) + " " + cmd
        raise RuntimeError(f"claude exited immediately; to see why run: cd {claude._shquote(cwd)} && {cmd}")


def canonical_name(reg, name):
    """Current name for `name`: itself, or the session that took it over in a rename (its alias)."""
    if name in reg:
        return name
    for k, v in reg.items():
        if name in (v.get("aliases") or []):
            return k
    return name


def name_in_use(reg, name):
    """Taken as a session name or as a renamed session's alias (an alias still receives that session's
    hook events, so it must not be reused while the session exists)."""
    return name in reg or any(name in (v.get("aliases") or []) for v in reg.values())


def rename_session(old, new):
    """Rename a session everywhere outside the daemon's memory: tmux (live), registry (old name kept as an
    alias), and its hooks files. Returns True if the session was running. Raises ValueError."""
    if not core.valid_name(new):
        raise ValueError("name: letters, digits, - and _ (max 32)")
    if tmuxctl.tmux("has-session", "-t", "=" + tmuxctl.tmux_name(new), check=False).returncode == 0:
        raise ValueError(f"tmux session {tmuxctl.tmux_name(new)!r} already exists")
    with registry_locked() as reg:
        old = canonical_name(reg, old)
        if old not in reg:
            raise ValueError(f"unknown session {old!r}")
        if old == new:
            return old in tmuxctl.tmux_managed()
        if name_in_use(reg, new) and new not in (reg[old].get("aliases") or []):
            raise ValueError(f"the name {new!r} is already taken")
        live = old in tmuxctl.tmux_managed()
        if live:
            tmuxctl.tmux("rename-session", "-t", "=" + tmuxctl.tmux_name(old), tmuxctl.tmux_name(new))
            tmuxctl.tmux("set-option", "-t", "=" + tmuxctl.tmux_name(new) + ":", "@grovy", new)
            tmuxctl.tmux("set-environment", "-t", "=" + tmuxctl.tmux_name(new), "GROVY_SESSION", new)
        if live and kind_of(reg[old]) == "sdk":   # the runner's socket (bound, so it keeps working under its new name)
            try:
                os.rename(core.sdk_sock_path(old), core.sdk_sock_path(new))
            except OSError:
                pass
        entry = reg.pop(old)
        entry["name"] = new
        if entry.get("config") == claude.session_fingerprint(old, kind_of(entry)):   # it covers the name (in the hook
            entry["config"] = claude.session_fingerprint(new, kind_of(entry))        # commands): still up to date
        entry["aliases"] = sorted((set(entry.get("aliases") or []) | {old}) - {new})
        reg[new] = entry
    kind = kind_of(entry)
    claude.hook_settings(new, kind=kind)  # used on its next start
    if live:            # the running Claude points at the old file: make it report the new name too
        claude.hook_settings(new, file_name=old, kind=kind)
    return live


def kill_session(name):
    if not tmuxctl.tmux_alive(name):
        raise ValueError(f"no live managed session {name!r}")
    tmuxctl.tmux("kill-session", "-t", "=" + tmuxctl.tmux_name(name))
    client.notify_daemon({"type": "refresh"})


def resume_session(name, fresh=False, trust=None):
    """Restart an exited session with its original flags, continuing its last conversation when one
    was saved. Returns a human-readable outcome. Raises ValueError/RuntimeError; a ValueError holding an Untrusted when
    the folder isn't trusted, unless `trust` is the folder the user said yes to (True: the CLI's --trust)."""
    reg = registry().get(name)
    if not reg:
        raise ValueError(f"unknown session {name!r}")
    if tmuxctl.tmux_alive(name):
        raise ValueError(f"{name} is already running")
    sid = reg.get("claude_session_id")
    note = ""
    home = resume_home(reg)
    where = {"profile": reg["profile"]} if reg.get("profile") else {"config_dir": home or None}
    refused = resume_refused(reg)
    if refused:
        if trust is not True and trust != refused.folder:
            raise ValueError(refused)
        projects.trust_folder(reg["cwd"], home)
    if not fresh and (not sid or not transcript_exists(sid, projects.claude_home(home))):
        fresh, note = True, " (previous conversation was never saved: started a new one)"
    extra = list(reg.get("args") or []) + ([] if fresh else ["--resume", sid])
    start_session(name, reg["cwd"], extra, kind_of(reg), **where)
    check_started(name, reg["cwd"], extra, kind=kind_of(reg))
    return f"resumed {name}" + (" with a new conversation" if fresh else f" (conversation {sid})") + note
