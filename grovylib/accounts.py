"""Named Claude Code logins. Only profile names go to the browser."""
import os
import subprocess
from pathlib import Path

from . import core


def root():
    return Path(core.state_dir()).absolute() / "accounts"


def profiles():
    try:
        return sorted(p.name for p in root().iterdir() if core.valid_name(p.name)
                      and not p.is_symlink() and (p / ".signed-in").is_file())
    except FileNotFoundError:
        return []


def directory(profile):
    if not core.valid_name(profile) or profile not in profiles():
        raise ValueError("unknown Claude account profile")
    return str(root() / profile)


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
    path = root() / args.profile
    if path.is_symlink():
        core.die("profile must not be a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    cmd = [claude.claude_cmd(), "auth", "login"]
    if args.email:
        cmd.extend(["--email", args.email])
    try:
        status = subprocess.run(cmd, env=environment(path)).returncode
        if status == 0:
            (path / ".signed-in").touch(mode=0o600)
        return status
    except OSError as exc:
        core.die(str(exc))
