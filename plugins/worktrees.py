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
import filecmp
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time

GIT_TIMEOUT = 60
CREATE_SECONDS = 25          # making a worktree plus copying .worktreeinclude stops after this long (routes get 30s)
# Settings a repository's own .git/config could use to make the reading commands (list, status) run a program: off,
# as plugins/git.py does. `git worktree add` still runs the repo's checkout hooks and filters, as any checkout of a
# trusted repo does.
GIT = ["git", "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "color.ui=false"]
OUT_MAX = 64 * 1024 * 1024   # a big .worktreeinclude pattern (a whole .venv) lists many files; no cap on what is copied
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
DEFAULT_TEMPLATE = "{repo_path}/.claude/worktrees/{name}"
PLACEHOLDER = re.compile(r"\{(\w*)\}")
STATUS_WORKERS = 8
WHO = threading.local()   # .user: whether the route or command running on this thread is the user's (the phone)
# For anyone else (a session, a script): the repository's own hooks never run inside the daemon, where Claude Code's
# permission prompts can't see them.
NO_HOOKS = ["-c", "core.hooksPath=/dev/null"]


class Fail(Exception):
    def __init__(self, status, msg, **extra):
        super().__init__(msg)
        self.status, self.extra = status, extra


def _env():
    """The daemon's environment without GIT_* (a stray GIT_DIR would point every command at another repository)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", LC_ALL="C")
    return env


def git(cwd, *args, ok=(0,), stdin=None, timeout=GIT_TIMEOUT):
    """git in `cwd` (argument array, no credential prompt, no fsmonitor; see GIT): stdout, or Fail with git's own message. It runs in a process group of its own that the deadline kills whole."""
    try:
        p = subprocess.Popen(GIT + ([] if getattr(WHO, "user", True) else NO_HOOKS) + ["-C", cwd, *args], env=_env(), start_new_session=True, text=True,
                             stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        raise Fail(500, f"can't run git: {e}") from None
    try:
        out, err = p.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:   # a grandchild that left the group may still hold the pipes: don't wait on it for ever
            p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise Fail(504, f"git {args[0]} took more than {timeout}s") from None
    if p.returncode not in ok:
        raise Fail(409, (err or out).strip()[-600:] or f"git {args[0]} failed")
    return out[:OUT_MAX]


def default_branch(repo):
    """origin's HEAD if it has one locally, else main, else master (as Issues does), else the main checkout's own
    branch (never just the first name in the list: that could be a worktree's branch)."""
    out = git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", ok=(0, 1)).strip()
    heads = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split()
    if out.startswith("origin/") and out[7:] in heads:
        return out[7:]
    for b in ("main", "master"):
        if b in heads:
            return b
    own = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", ok=(0, 1)).strip()
    return own if own in heads else heads[0] if heads else None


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
    repos = {os.path.realpath(os.path.expanduser(k)): v for k, v in (cfg.get("repos") or {}).items()}
    return repos.get(repo) or cfg.get("path") or DEFAULT_TEMPLATE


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
    named = {n for n in git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-from=.worktreeinclude").split("\0") if n}
    if not named:
        return []
    ignored = {n for n in git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard").split("\0") if n}
    return sorted(named & ignored)


def _make_parents(real_dest, rel):
    """Make the folders `rel` sits in under the worktree, one by one, refusing to go through a link: a branch can track
    `conf -> /elsewhere`, and a copy into conf/ must not land outside. False if a folder on the way is a link."""
    p = real_dest
    for part in os.path.dirname(rel).split("/"):
        if not part:
            continue
        p = os.path.join(p, part)
        if os.path.islink(p):
            return False
        if not os.path.isdir(p):
            os.mkdir(p)
    return True


def copy_included(repo, dest, seconds=CREATE_SECONDS, protected=None):
    """Copy those files into the new worktree (never over a file that is there, never through a link, for at most
    `seconds`; one file already being copied isn't cut short). Returns (copied, [problems]). protected: grovy.protected
    when the caller isn't the user: a file in grovy's own folders (GROVY_HOME kept in the repository) is skipped."""
    copied, problems = 0, []
    real_repo, real_dest = os.path.realpath(repo), os.path.realpath(dest)
    deadline = time.monotonic() + seconds
    for rel in include_files(repo):
        if time.monotonic() > deadline:
            problems.append(f"stopped after {seconds}s: the files from {rel} on were not copied")
            break
        src, dst = os.path.join(repo, rel), os.path.join(real_dest, rel)
        try:
            if not _make_parents(real_dest, rel):
                problems.append(f"{rel}: it is in a folder that is a link, skipped")
                continue
            if os.path.lexists(dst):
                continue
            if protected is not None and protected(os.path.realpath(src)):
                problems.append(f"{rel}: in grovy's own folders (only you can copy it), skipped")
                continue
            if os.path.islink(src):
                if not inside(os.path.realpath(src), real_repo):
                    problems.append(f"{rel}: a link that leaves the repository, skipped")
                    continue
                target = os.readlink(src)
                if os.path.isabs(target) and inside(os.path.normpath(target), real_repo):   # keep it inside the worktree
                    target = os.path.join(real_dest, os.path.relpath(os.path.normpath(target), real_repo))
                os.symlink(target, dst)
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
        n = uncommitted(path)
        return None if n is None else len(n)

    def uncommitted(path):
        """The uncommitted files (untracked included), or None when that isn't known: git failed or was too slow, or the
        repository's own config defines a filter (`git status` would run it: as plugins/git.py does, fail closed)."""
        try:
            found = git(path, "config", "-z", "--show-scope", "--get-regexp", r"^filter\.", ok=(0, 1), timeout=15).split("\0")
            if any(scope not in ("global", "system") for scope in found[0:-1:2]):
                return None
            out = git(path, "status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=all",
                      timeout=15)
        except Fail:
            return None
        entries, names, i = out.split("\0"), [], 0
        while i < len(entries):   # -z: a rename or copy is followed by its old path as an entry of its own
            e = entries[i]
            i += 1
            if len(e) > 3 and e[2] == " ":
                names.append(e)
                if e[0] in "RC" or e[1] in "RC":
                    i += 1
        return names

    def submodules(path):
        """Submodules checked out in the worktree: their own uncommitted work isn't looked at (`git status` here skips
        them, as plugins/git.py does) and `--force` deletes it, so each counts as a risk. None when not known."""
        try:
            out = git(path, "ls-files", "-z", "--stage", timeout=15)
        except Fail:
            return None
        mods = [e.split("\t", 1)[1] for e in out.split("\0") if e.startswith("160000 ") and "\t" in e]
        return [m for m in mods if os.path.lexists(os.path.join(path, m, ".git"))]

    def ignored(repo, path):
        """Git-ignored files and folders in the worktree (they are deleted with it, `git worktree remove` or not), not
        counting the ones `.worktreeinclude` copied there from the main checkout and nobody changed. A wholly ignored
        folder (node_modules/, .venv/) counts once. None when not known."""
        try:
            names = [n for n in git(path, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory",
                                    timeout=15).split("\0") if n]
            copied = set(include_files(repo)) if names else set()
        except Fail:
            return None

        def same(rel):   # an untouched copy of the main checkout's file
            try:
                return rel in copied and filecmp.cmp(os.path.join(repo, rel), os.path.join(path, rel), shallow=False)
            except OSError:
                return False

        out = []
        for rel in names:
            if not rel.endswith("/"):
                if not same(rel):
                    out.append(rel)
                continue
            inside_copies = [c for c in copied if c.startswith(rel)]
            if not inside_copies:   # nothing was copied in there: the folder is the user's
                out.append(rel)
                continue
            for top, dirs, files in os.walk(os.path.join(path, rel)):   # a copied folder: only what changed in it
                dirs.sort()
                for f in sorted(files):
                    r = os.path.relpath(os.path.join(top, f), path)
                    if not same(r):
                        out.append(r)
        return out

    def seen(head, unc, ign):
        """What exactly the user is shown as lost: a consent covers these files and this commit, no others."""
        return hashlib.sha256(json.dumps([head, unc, ign]).encode()).hexdigest()[:32]

    def issue_paths():
        """The worktrees Issues made (its sessions know them): removed by Issues' Discard, never from here."""
        return {os.path.realpath(s["issue"]["worktree"]) for s in grovy.sessions()
                if isinstance(s.get("issue"), dict) and s["issue"].get("worktree")}

    def listing(repo):
        rows = parse_worktrees(git(repo, "worktree", "list", "--porcelain"))
        rows = [r for r in rows if os.path.realpath(r["path"]) != repo]
        for r in rows:
            r["name"] = os.path.basename(r["path"])
            r["missing"] = not os.path.isdir(r["path"])
        mine = issue_paths()
        for r in rows:
            r["issue"] = os.path.realpath(r["path"]) in mine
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
        # where Claude is now (`cwd` follows its `cd`) or where it was started: either way it has the folder open
        return [s["name"] for s in grovy.sessions() if s.get("state") != "exited"
                and any(inside(os.path.realpath(c), path) for c in (s.get("cwd"), s.get("start_cwd")) if c)]

    def guarded(fn):
        def run(request):
            args = request.body if request.method == "POST" else request.query
            # a route is the phone's (behind the login); a command says who calls
            WHO.user = getattr(getattr(request, "caller", None), "is_user", True)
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
        started = time.monotonic()
        dest = fill(template_for(load_config(grovy), repo), repo, name)
        # grovy never offers a folder under $TMPDIR or the home folder itself (projects.trusted_projects): a worktree
        # put there by worktrees.json could be made but never started in
        tmp = os.path.realpath(os.environ.get("TMPDIR", "/tmp"))
        real = os.path.realpath(dest)
        if (inside(real, tmp) and not inside(repo, tmp)) or real == os.path.realpath(os.path.expanduser("~")):
            raise Fail(400, f"{dest}: sessions aren't started under {tmp} or in your home folder itself; "
                            "choose another place in worktrees.json")
        if inside(dest, repo):   # a folder the repo tracks as a link (.claude -> /elsewhere) must not move the worktree
            p = repo
            for part in os.path.relpath(dest, repo).split(os.sep)[:-1]:
                p = os.path.join(p, part)
                if os.path.islink(p):
                    raise Fail(409, f"{p} is a link: a worktree inside the repository isn't made through one")
        with lock:
            heads = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split()
            if name in heads:   # resume an existing branch (git refuses if another worktree has it checked out)
                make = ["worktree", "add", "--", dest, name]
            else:
                base = base or default_branch(repo)
                if not isinstance(base, str) or base.startswith("-") or base not in heads:
                    raise Fail(400, f"base: no local branch {base!r}")
                make = ["worktree", "add", "-b", name, "--", dest, base]
            if not getattr(WHO, "user", True):   # a checkout runs the repository's own filters: not for anyone else
                found = git(repo, "config", "-z", "--show-scope", "--get-regexp", r"^filter\.", ok=(0, 1),
                            timeout=15).split("\0")
                if any(scope not in ("global", "system") for scope in found[0:-1:2]):
                    raise Fail(409, "the repository's own config defines a filter, which a checkout would run: make "
                                    "this worktree from the phone")
            if os.path.lexists(dest):
                raise Fail(409, f"{dest} already exists")
            git(repo, *make)   # git makes the parent folders; nothing is touched if it refuses
            dest = os.path.realpath(dest)   # trusted folders are compared as realpaths
            if inside(dest, repo):
                exclude_in_repo(repo, dest)
            left = CREATE_SECONDS - (time.monotonic() - started)
            try:
                if left < 1:
                    copied, problems = 0, [f"making the worktree took {int(time.monotonic() - started)}s: "
                                           ".worktreeinclude's files were not copied"]
                else:
                    copied, problems = copy_included(repo, dest, left,
                                                       None if getattr(WHO, "user", True) else grovy.protected)
            except Fail as e:   # the worktree is made; only the extras failed
                copied, problems = 0, [str(e)]
        return {"path": dest, "branch": name, "created_branch": name not in heads, "copied": copied, "problems": problems}

    @grovy.route("POST", "remove")
    @guarded
    def remove(args):
        path = args.get("path")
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
            if path in issue_paths():
                raise Fail(409, "this worktree belongs to an issue: use that issue's Discard (or Finish) instead")
            if row["locked"]:   # git refuses it without a double --force: grovy never gives that
                raise Fail(409, f"this worktree is locked: unlock it first (git worktree unlock {path})")
            sess = running_in(path)
            if sess and not args.get("check"):   # even a confirmed removal never pulls a folder out from under a session
                raise Fail(409, "a session is running in it: stop it first", sessions=sess)
            default = default_branch(repo)
            risks = {}
            unc = uncommitted(path)
            if unc is None or unc:
                risks["uncommitted"] = "unknown" if unc is None else len(unc)
            ign = ignored(repo, path)
            if ign is None or ign:
                risks["ignored"] = "unknown" if ign is None else len(ign)
            mods = submodules(path)
            if mods is None or mods:
                risks["submodules"] = "unknown" if mods is None else len(mods)
            born = git(path, "rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1)).strip()   # a new branch has no commit yet
            if born and row["detached"]:   # commits no branch (and no remote) keeps: gone for good with the worktree
                ahead = git(path, "rev-list", "--count", "HEAD", "--not", "--branches", "--remotes").strip()
                if ahead.isdigit() and int(ahead):
                    risks["detached"] = int(ahead)
            elif born and default:   # commits on no branch of the repo's main line and on no remote: only on this branch
                ahead = git(path, "rev-list", "--count", "HEAD", "--not", default, "--remotes").strip()
                if ahead.isdigit() and int(ahead):
                    risks["unmerged"] = int(ahead)
            digest = seen(born, unc, [ign, mods])
            if args.get("check"):   # what removing it would put at risk, changing nothing
                return {"risks": risks, "seen": digest, "sessions": sess, "branch": row["branch"], "default": default}
            # the consent is for exactly the risks the user was shown (the same files, not just as many): anything that
            # changed since needs a new look
            if risks and (args.get("confirm") != risks or args.get("seen") != digest):
                raise Fail(409, "what would be lost has changed: look again", risks=risks, branch=row["branch"])
            git(repo, "worktree", "remove", *(["--force"] if risks else []), "--", path)
            kept = None
            if args.get("delete_branch") is True and row["branch"]:
                if row["branch"] == default:
                    kept = "it is the default branch"
                else:
                    try:
                        git(repo, "branch", "-d", "--", row["branch"])
                    except Fail as e:
                        kept = str(e)
        return {"removed": path, "branch": row["branch"], "branch_kept": kept}

    # ---- The same, as commands (docs/commands.md): `grovy worktrees list ~/dev/app`, grovy.call("worktrees.new", ..).
    # Each runs the route's own function (a command's call has .query and .body = its arguments). Removing one is
    # yours alone: what it would lose is shown to you, and your yes covers exactly that.
    def wt_args(props, required):
        return {"type": "object", "required": list(required), "properties": props}

    repo_path = {"$ref": "grovy:path", "description": "the repository's main checkout (a folder grovy trusts)"}

    def changes(fn):   # a write: watches over the listing are recomputed after it, whatever happened
        def run(call):
            try:
                return fn(call)
            finally:
                grovy.invalidate("worktrees")
        return run

    grovy.define("list", list_, wt_args({"path": repo_path}, ["path"]), read=True, depends=["worktrees"],
                 caller_independent=True, volatile=[],
                 doc="A repository's linked worktrees (wherever git says they are), its branches, and where a new one "
                     "would go.")
    grovy.define("new", changes(create), wt_args({
        "path": repo_path,
        "name": {"type": "string", "maxLength": 64, "description": "the worktree's (and its branch's) name"},
        "base": {"type": "string", "maxLength": 255, "description": "the branch a new branch starts from (default: the "
                 "repository's default branch)"}}, ["path", "name"]),
        doc="Make a worktree: a new branch NAME from base (or an existing branch NAME), where worktrees.json says, "
            "with the git-ignored files .worktreeinclude lists copied in.")
    grovy.define("remove", changes(remove), wt_args({
        "path": {"$ref": "grovy:path", "description": "the worktree's folder"},
        "check": {"type": "boolean", "default": False,
                  "description": "only say what removing it would put at risk (risks, seen), changing nothing"},
        "confirm": {"type": "object", "additionalProperties": True, "description": "the risks you were shown"},
        "seen": {"type": "string", "maxLength": 64, "description": "the `seen` you were shown with them"},
        "delete_branch": {"type": "boolean", "default": False, "description": "delete its branch too (git branch -d)"}},
        ["path"]), user_only=True, destructive=True,
        doc="Remove a linked worktree (refused while a session runs in it, or for an issue's). With uncommitted, "
            "ignored or unmerged work, only with confirm and seen as check gave them. Yours alone.")
