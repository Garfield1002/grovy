"""Worktrees (built-in plugin): the daemon side of extensions/worktrees.js.

Lists a repository's git worktrees (wherever they live: git itself says), creates one (where
~/.config/grovy/worktrees.json says, copying the git-ignored files that `.worktreeinclude` lists) and removes one.
Everything starts from a main checkout that grovy already trusts; nothing here touches a folder outside a trusted
repository or the folder a worktree is made in. Issues (grovylib/issues.py) makes its own worktrees and is not
involved: its worktrees simply show up in the list, as git lists them.

worktrees.json (all keys optional):
    {"path": "~/Documents/worktrees/{repo}/{name}",           // where new worktrees go; the default is
                                                                // {repo_path}/.claude/worktrees/{name}
     "repos": {"/home/me/dev/big-repo": "/fast-disk/{name}"}}   // the same, for one repository
{repo} is the repository folder's name, {repo_path} its full path, {name} what you called the worktree.
"""
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import threading

GIT_TIMEOUT = 60
OUT_MAX = 64 * 1024 * 1024   # a big .worktreeinclude pattern (a whole .venv) lists many files; no cap on what is copied
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
DEFAULT_TEMPLATE = "{repo_path}/.claude/worktrees/{name}"
PLACEHOLDER = re.compile(r"\{(\w*)\}")
STATUS_WORKERS = 8


class Fail(Exception):
    def __init__(self, status, msg, **extra):
        super().__init__(msg)
        self.status, self.extra = status, extra


def git(cwd, *args, ok=(0,), stdin=None, timeout=GIT_TIMEOUT):
    """git in `cwd` (argument array, no credential prompt): stdout, or Fail with git's own message."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=timeout, env=env,
                           input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Fail(504, f"git {args[0]} took more than {timeout}s") from None
    except OSError as e:
        raise Fail(500, f"can't run git: {e}") from None
    if r.returncode not in ok:
        raise Fail(409, (r.stderr or r.stdout).strip()[-600:] or f"git {args[0]} failed")
    return r.stdout[:OUT_MAX]


def default_branch(repo):
    """origin's HEAD if it has one locally, else main, else master (as Issues does)."""
    out = git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", ok=(0, 1)).strip()
    heads = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split()
    if out.startswith("origin/") and out[7:] in heads:
        return out[7:]
    for b in ("main", "master"):
        if b in heads:
            return b
    return heads[0] if heads else None


def parse_worktrees(out):
    """`git worktree list --porcelain` -> [{path, head, branch|None, detached, locked, missing}], main checkout first."""
    rows, cur = [], None
    for line in out.split("\n") + [""]:
        if not line:
            if cur:
                rows.append(cur)
            cur = None
        elif line.startswith("worktree "):
            cur = {"path": line[9:], "head": None, "branch": None, "detached": False, "locked": False, "bare": False}
        elif cur is not None:
            key, _, val = line.partition(" ")
            if key == "HEAD":
                cur["head"] = val
            elif key == "branch":
                cur["branch"] = val[len("refs/heads/"):] if val.startswith("refs/heads/") else val
            elif key == "detached":
                cur["detached"] = True
            elif key == "locked":
                cur["locked"] = True
            elif key == "bare":
                cur["bare"] = True
    return [r for r in rows if not r["bare"]]


def load_config(grovy):
    p = os.path.join(grovy.config_dir(), "worktrees.json")
    try:
        with open(p) as f:
            c = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise Fail(400, f"{p}: {e}") from None
    if not isinstance(c, dict) or not isinstance(c.get("path", ""), str) \
            or not isinstance(c.get("repos", {}), dict) or not all(isinstance(v, str) for v in c.get("repos", {}).values()):
        raise Fail(400, f'{p}: expected {{"path": "...", "repos": {{"/repo": "..."}}}}')
    return c


def template_for(cfg, repo):
    t = (cfg.get("repos") or {}).get(repo) or cfg.get("path") or DEFAULT_TEMPLATE
    return t


def fill(template, repo, name):
    """The folder a worktree called `name` goes in: the template with ~ and {repo}, {repo_path}, {name} replaced."""
    values = {"repo": os.path.basename(repo), "repo_path": repo, "name": name}

    def one(m):
        if m.group(1) not in values:
            raise Fail(400, f"worktrees.json: unknown {{{m.group(1)}}} in {template!r} (use {{repo}}, {{repo_path}}, {{name}})")
        return values[m.group(1)]
    path = os.path.expanduser(PLACEHOLDER.sub(one, template))
    if not os.path.isabs(path):
        raise Fail(400, f"worktrees.json: {template!r} is not an absolute path")
    return os.path.normpath(path)


def show_template(template, repo):
    """The template as shown to the user: {repo} and {repo_path} filled in, {name} left for them to see."""
    values = {"repo": os.path.basename(repo), "repo_path": repo}
    return os.path.expanduser(PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), template))


def inside(path, folder):
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def include_files(repo):
    """Files `.worktreeinclude` (gitignore syntax) lists that git ignores: the ones a fresh worktree lacks and a project
    needs (.env, a local config). Tracked files are in the worktree already, and untracked, unignored ones are not
    meant to be carried over."""
    if not os.path.isfile(os.path.join(repo, ".worktreeinclude")):
        return []
    named = [n for n in git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-from=.worktreeinclude").split("\0") if n]
    if not named:
        return []
    ignored = set(git(repo, "check-ignore", "-z", "--stdin", ok=(0, 1), stdin="\0".join(named) + "\0").split("\0"))
    return [n for n in named if n in ignored]


def copy_included(repo, dest):
    """Copy those files into the new worktree (never over a file that is there). Returns (copied, [problems])."""
    copied, problems = 0, []
    real_repo = os.path.realpath(repo)
    for rel in include_files(repo):
        src, dst = os.path.join(repo, rel), os.path.join(dest, rel)
        try:
            if os.path.lexists(dst):
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.islink(src):
                if not inside(os.path.realpath(src), real_repo):
                    problems.append(f"{rel}: a link that leaves the repository, skipped")
                    continue
                os.symlink(os.readlink(src), dst)
            elif os.path.isfile(src):
                shutil.copy2(src, dst)
            else:
                continue
            copied += 1
        except OSError as e:
            problems.append(f"{rel}: {e.strerror or e}")
    return copied, problems


def exclude_in_repo(repo, dest):
    """A worktree made inside the repository must not show up in its `git status`: add it to .git/info/exclude (local)."""
    rel = os.path.relpath(dest, repo)
    line = "/.claude/worktrees/" if rel.startswith(".claude/worktrees/") else "/" + rel + "/"
    p = os.path.join(repo, ".git", "info", "exclude")
    try:
        try:
            with open(p) as f:
                if line in f.read().split("\n"):
                    return
        except FileNotFoundError:
            os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def setup(grovy):
    lock = threading.Lock()   # one worktree being made or removed at a time (git locks too, but its message is worse)

    def main_checkout(path):
        """`path` if it is the main checkout of a repository grovy trusts, else Fail."""
        if not isinstance(path, str) or not os.path.isabs(path):
            raise Fail(400, "path: the repository's folder")
        real = os.path.realpath(path)
        trusted = {os.path.realpath(p) for p in grovy.trusted_projects()}
        if real not in trusted:
            raise Fail(400, "pick one of the folders Claude already trusts")
        if not os.path.isdir(os.path.join(real, ".git")):
            raise Fail(400, "that folder isn't the main checkout of a git repository")
        return real

    def dirty(path):
        try:
            return len([x for x in git(path, "status", "--porcelain", timeout=15).split("\n") if x])
        except Fail:
            return None

    def listing(repo):
        rows = parse_worktrees(git(repo, "worktree", "list", "--porcelain"))
        rows = [r for r in rows if os.path.realpath(r["path"]) != repo]
        for r in rows:
            r["name"] = os.path.basename(r["path"])
            r["missing"] = not os.path.isdir(r["path"])
        live = [r for r in rows if not r["missing"]]
        with concurrent.futures.ThreadPoolExecutor(STATUS_WORKERS) as ex:
            for r, d in zip(live, ex.map(lambda r: dirty(r["path"]), live)):
                r["dirty"] = d
        for r in rows:
            try:
                r["mtime"] = os.stat(r["path"]).st_mtime
            except OSError:
                r["mtime"] = 0
            r.setdefault("dirty", None)
        rows.sort(key=lambda r: -r["mtime"])
        return rows

    def running_in(path):
        return [s["name"] for s in grovy.sessions() if s.get("state") != "exited" and s.get("cwd")
                and inside(os.path.realpath(s["cwd"]), path)]

    def guarded(fn):
        def run(request):
            args = request.body if request.method == "POST" else request.query
            if not isinstance(args, dict):
                return 400, {"error": "expected a JSON object"}
            try:
                return fn(args)
            except Fail as e:
                return e.status, dict(e.extra, error=str(e))
        return run

    @grovy.route("GET", "list")
    @guarded
    def list_(args):
        repo = main_checkout(args.get("path"))
        cfg = load_config(grovy)
        branches = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split()
        return {"repo": repo, "default": default_branch(repo), "branches": branches,
                "worktrees": listing(repo),
                "main": {"branch": git(repo, "branch", "--show-current").strip() or None, "dirty": dirty(repo)},
                "location": show_template(template_for(cfg, repo), repo)}

    @grovy.route("POST", "create")
    @guarded
    def create(args):
        repo = main_checkout(args.get("path"))
        name, base = args.get("name"), args.get("base")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name) or ".." in name or name.endswith(".lock"):
            raise Fail(400, "name: letters, digits, . _ - only, starting with a letter or digit")
        dest = fill(template_for(load_config(grovy), repo), repo, name)
        with lock:
            heads = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split()
            if name in heads:   # resume an existing branch (git refuses if another worktree has it checked out)
                make = ["worktree", "add", dest, name]
            else:
                base = base or default_branch(repo)
                if base not in heads:
                    raise Fail(400, f"base: no local branch {base!r}")
                make = ["worktree", "add", "-b", name, dest, base]
            if os.path.lexists(dest):
                raise Fail(409, f"{dest} already exists")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if inside(dest, repo):
                exclude_in_repo(repo, dest)
            git(repo, *make)
            try:
                copied, problems = copy_included(repo, dest)
            except Fail as e:   # the worktree is made; only the extras failed
                copied, problems = 0, [str(e)]
        return {"path": dest, "branch": name, "created_branch": name not in heads, "copied": copied, "problems": problems}

    @grovy.route("POST", "remove")
    @guarded
    def remove(args):
        path, force = args.get("path"), args.get("force") is True
        if not isinstance(path, str) or not os.path.isabs(path):
            raise Fail(400, "path: the worktree's folder")
        path = os.path.realpath(path)
        common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", ok=(0, 128)).strip()
        if not common:
            raise Fail(400, "that folder isn't a git worktree")
        repo = main_checkout(os.path.dirname(os.path.realpath(common)))
        row = next((r for r in parse_worktrees(git(repo, "worktree", "list", "--porcelain"))
                    if os.path.realpath(r["path"]) == path), None)
        if not row or path == repo:
            raise Fail(400, "that isn't one of this repository's linked worktrees")
        with lock:
            sess = running_in(path)
            if sess and not args.get("check"):   # even a confirmed removal never pulls a folder out from under a session
                raise Fail(409, "a session is running in it: stop it first", sessions=sess)
            default = default_branch(repo)
            risks = {}
            n = dirty(path)
            if n:
                risks["uncommitted"] = n
            if default:   # commits that are on no branch of the repo's main line and on no remote: only here
                ahead = git(path, "rev-list", "--count", "HEAD", "--not", default, "--remotes").strip()
                if ahead.isdigit() and int(ahead):
                    risks["unmerged"] = int(ahead)
            if args.get("check"):   # what removing it would put at risk, changing nothing
                return {"risks": risks, "sessions": sess, "branch": row["branch"], "default": default}
            if risks and not force:
                raise Fail(409, "not safe to remove without your say-so", risks=risks, branch=row["branch"])
            git(repo, "worktree", "remove", *(["--force"] if force else []), path)
            kept = None
            if args.get("delete_branch") is True and row["branch"]:
                if row["branch"] == default:
                    kept = "it is the default branch"
                else:
                    try:
                        git(repo, "branch", "-d", row["branch"])
                    except Fail as e:
                        kept = str(e)
        return {"removed": path, "branch": row["branch"], "branch_kept": kept}
