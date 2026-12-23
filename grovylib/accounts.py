"""Select Claude Code's own configuration directory. Claude manages sign-in."""
import os
import subprocess
from pathlib import Path

from . import core, projects


def profiles():
    default = Path(projects.claude_home())
    names = []
    for path in Path.home().glob(".claude-*"):
        alias = path.name.removeprefix(".claude-")
        if core.valid_name(alias) and path != default and path.is_dir() and not path.is_symlink():
            names.append(alias)
    return sorted(names)


def directory(profile):
    if profile is None:
        return projects.claude_home()
    if not core.valid_name(profile):
        raise ValueError("invalid Claude account profile")
    path = Path.home() / (".claude-" + profile)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("unknown Claude account profile")
    return str(path)


# Inherited API credentials would override Claude's profile login.
OVERRIDES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
             "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR")


def environment(path):
    env = dict(os.environ, CLAUDE_CONFIG_DIR=str(path))
    for key in OVERRIDES:
        env.pop(key, None)
    return env


def login(args):
    from . import claude
    if not core.valid_name(args.profile):
        core.die("profile names use letters, digits, - and _ (max 32)")
    path = Path.home() / (".claude-" + args.profile)
    if path.is_symlink():
        core.die("profile must not be a symlink")
    cmd = [claude.claude_cmd(), "auth", "login"]
    if args.email:
        cmd.extend(["--email", args.email])
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        return subprocess.run(cmd, env=environment(path)).returncode
    except OSError as exc:
        core.die(str(exc))
