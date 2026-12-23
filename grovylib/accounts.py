"""Claude accounts: each is a Claude Code configuration directory, ~/.claude-NAME. Claude manages the sign-in.

"No account" (profile None) is Claude's default, which is NOT the same as CLAUDE_CONFIG_DIR=~/.claude: with the variable
set, Claude reads $CLAUDE_CONFIG_DIR/.claude.json (trusted folders, MCP servers, first-run state) instead of
~/.claude.json (verified, 2.1.357). So the variable is only ever set for an account, or when the user had set it."""
import os
import subprocess
from pathlib import Path

from . import core, projects

# Inherited, these would send an account's session to another login or another provider.
OVERRIDES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",
             "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
             "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
             "CLAUDE_CODE_USE_FOUNDRY")


def _path(profile):
    return Path.home() / (".claude-" + profile)


def _is_account(path):
    """A folder Claude has used as its configuration directory; other tools have a ~/.claude-something too."""
    return path.is_dir() and not path.is_symlink() and any(
        (path / f).is_file() for f in (".claude.json", ".credentials.json"))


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


def from_environment():
    """The account this process's CLAUDE_CONFIG_DIR names (`CLAUDE_CONFIG_DIR=~/.claude-work grovy new ...`, or `grovy
    new` run by a session of that account), or None."""
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "/")
    name = path.name.removeprefix(".claude-")
    if path.name != name and core.valid_name(name) and path == _path(name) and _is_account(path):
        return name
    return None


def env_prefix(profile, config_dir=None):
    """The `env` command that removes what must not reach a session's Claude from the environment it inherits (tmux's)."""
    drop = OVERRIDES if profile is not None else () if config_dir else ("CLAUDE_CONFIG_DIR",)
    return ["env", *(arg for key in drop for arg in ("-u", key))] if drop else []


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
