"""Claude accounts: each is a Claude Code configuration directory, ~/.claude-NAME. Claude manages the sign-in.

"No account" (profile None) is Claude's default, which is NOT the same as CLAUDE_CONFIG_DIR=~/.claude: with the variable
set, Claude reads $CLAUDE_CONFIG_DIR/.claude.json (trusted folders, MCP servers, first-run state) instead of
~/.claude.json (verified, 2.1.357). So the variable is only ever set for an account, or when the user had set it.

A session's `home` is the CLAUDE_CONFIG_DIR its Claude runs with ("" when it has none): entry_home() reads it from the
registry, and trust, resume, side questions, commands and "already open" all go by it, never by an account's name."""
import os
import subprocess
from pathlib import Path

from . import core, projects, tmuxctl

# Inherited, these would send an account's session to another login or another provider.
OVERRIDES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",
             "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
             "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
             "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
             "CLAUDE_CODE_USE_MANTLE", "CLAUDE_CODE_USE_GATEWAY", "ANTHROPIC_UNIX_SOCKET", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
             "CLAUDE_CODE_SESSION_ACCESS_TOKEN", "CLAUDE_SECURESTORAGE_CONFIG_DIR")


def _path(profile):
    return Path.home() / (".claude-" + profile)


def _is_account(path):
    """A folder Claude has used as its configuration directory; other tools have a ~/.claude-something too."""
    try:
        return path.is_dir() and not path.is_symlink() and any(
            (path / f).is_file() for f in (".claude.json", ".credentials.json"))
    except OSError:   # a folder that can't be read (another user's, say)
        return False


def profiles():
    default = Path(projects.claude_home())
    names = []
    for path in Path.home().glob(".claude-*"):
        alias = path.name.removeprefix(".claude-")
        if core.valid_name(alias) and path != default and _is_account(path):
            names.append(alias)
    return sorted(names)


def directory(profile):
    """The configuration directory of an account (None: the default one). ValueError when there is no such account."""
    if profile is None:
        return projects.claude_home()
    if not core.valid_name(profile):
        raise ValueError("invalid Claude account name")
    path = _path(profile)
    if not _is_account(path):
        raise ValueError(f"unknown Claude account {profile!r}")
    return str(path)


def _tmux_dir():
    """The CLAUDE_CONFIG_DIR sessions would inherit from the tmux server's own environment, or None."""
    try:
        r = tmuxctl.tmux("show-environment", "-g", "CLAUDE_CONFIG_DIR", check=False)
    except (OSError, RuntimeError):   # no tmux here, or it hangs
        return None
    key, _, value = str(r.stdout).strip().partition("=")
    return value if r.returncode == 0 and key == "CLAUDE_CONFIG_DIR" and value else None


def _default_path():
    return os.path.join(core.state_dir(), "claude_home.json")


def adopt_default():
    """As the daemon starts: the CLAUDE_CONFIG_DIR of default sessions is its own, else tmux's. From here on it is this
    process's too, so the folders checked are the ones Claude will use; and it is written down for the CLI."""
    value = os.environ.get("CLAUDE_CONFIG_DIR") or _tmux_dir()
    if value:
        os.environ["CLAUDE_CONFIG_DIR"] = value
    core.atomic_write_json(_default_path(), {"config_dir": value})


def default_dir():
    """The CLAUDE_CONFIG_DIR of default sessions, or None: what the daemon wrote, else tmux's. Not this process's own: the
    CLI may run in a shell, or a session, of another account."""
    d = core.read_json(_default_path(), None)
    if isinstance(d, dict) and (d.get("config_dir") is None or isinstance(d["config_dir"], str)):
        return d.get("config_dir") or None
    return _tmux_dir()


def use_default():
    """In the CLI, before it starts a session: without a CLAUDE_CONFIG_DIR of its own, it goes by the default one."""
    if not os.environ.get("CLAUDE_CONFIG_DIR"):
        value = default_dir()
        if value:
            os.environ["CLAUDE_CONFIG_DIR"] = value


def entry_home(entry, unrecorded=None):
    """The `home` of a registry entry's session (see the top; no check that it exists). An entry from before it was
    recorded: `unrecorded`."""
    if entry.get("profile"):
        return str(_path(entry["profile"]))
    return (entry["config_dir"] or "") if "config_dir" in entry else unrecorded


def from_environment():
    """The account this process's CLAUDE_CONFIG_DIR names (`CLAUDE_CONFIG_DIR=~/.claude-work grovy new ...`, or `grovy
    new` run by a session of that account), or None: also when that folder is simply the user's default."""
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "/")
    name = path.name.removeprefix(".claude-")
    if path.name != name and core.valid_name(name) and path == _path(name) and _is_account(path) \
            and path != Path(default_dir() or "/"):
        return name
    return None


def env_prefix(profile, config_dir=None):
    """The `env` command that removes what must not reach a session's Claude from the environment it inherits (tmux's)."""
    drop = OVERRIDES if profile is not None else () if config_dir else ("CLAUDE_CONFIG_DIR",)
    return ["env", *(arg for key in drop for arg in ("-u", key))] if drop else []


def home_environment(home):
    """This process's environment, with the CLAUDE_CONFIG_DIR of a session's `home`."""
    env = dict(os.environ, CLAUDE_CONFIG_DIR=home)
    if not home:
        del env["CLAUDE_CONFIG_DIR"]
    return env


def environment(path):
    env = dict(os.environ, CLAUDE_CONFIG_DIR=str(path))
    for key in OVERRIDES:
        env.pop(key, None)
    return env


def login(args):
    from . import claude
    if not core.valid_name(args.profile):
        core.die("account names use letters, digits, - and _ (max 32)")
    path = _path(args.profile)
    if path.is_symlink():
        core.die("the account's folder must not be a symlink")
    cmd = [claude.claude_cmd(), "auth", "login"]
    if args.email:
        cmd.extend(["--email", args.email])
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        return subprocess.run(cmd, env=environment(path)).returncode
    except OSError as exc:
        core.die(str(exc))
