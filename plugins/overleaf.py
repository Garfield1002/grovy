"""grovy's built-in Overleaf plugin: pull and push the git repository a session works in, for extensions/overleaf.js
(⋯ → Overleaf). Overleaf projects can be shared as a git remote (https://git.overleaf.com/<project>), so an Overleaf
project cloned into a session's folder is just a git repository: this gives the phone a Pull / Push button over it, and
reviewing the `.tex` files is the ordinary Document-notes flow (plugins/doc.py, now extended to `.tex`).

grovy never sees your Overleaf token. You clone the project once yourself (or set a git credential helper / keychain),
and this plugin runs `git pull` / `git push` over that existing authentication — nothing about the credential is stored
or passed by grovy. The pull/push isn't Overleaf-specific; it works on any git remote, and the status says which host
the remote is (and whether it is Overleaf) so you can see what you're pulling from.

Routes (behind grovy's login, called with grovy.api() from the page):
    GET  /api/x/overleaf/status?session=S   -> branch, upstream, ahead/behind (as of the last fetch), dirty files, remote
    POST /api/x/overleaf/pull   {session}            -> git pull --ff-only (fetch + fast-forward; never a merge commit)
    POST /api/x/overleaf/push   {session, message?}  -> stage all, commit (if anything changed), then git push

Safety (docs/DESIGN.md, "Overleaf", has the reasons): git only runs in the folder Claude last reported working in,
never a path from the request, with argument arrays. Unlike the read-only git plugin (plugins/git.py), this one talks
to the network and runs the user's own git configuration, because that is how it authenticates — the session's folder
is a directory the user trusted when they started the session, the same trust Claude's shell already has there. It still
runs git in a process group with a deadline that kills the whole group (a hung network fetch, an askpass that waits),
caps output, and sets GIT_TERMINAL_PROMPT=0 so a missing credential fails fast instead of blocking the daemon on a
prompt that has no terminal. Pull is `--ff-only`, so it can never leave a half-finished merge or conflict markers
behind. Push stages everything and commits, which is why the page confirms it first. A plugin of your own named
overleaf.py (~/.config/grovy/plugins/) replaces this one.
"""
import os
import re
import signal
import subprocess
import tempfile
import threading
import time

# Switch off settings a repository's own config could use to run a program on these commands, but leave the user's
# credential helper, remote helpers and ssh/askpass alone: those are how `git push`/`git pull` authenticate, and the
# session's folder is trusted (see the module docstring). core.hooksPath=/dev/null disables repo hooks (pre-push, etc.).
GIT = ["git", "--no-pager", "--no-optional-locks", "-c", "color.ui=false", "-c", "core.fsmonitor=false",
       "-c", "log.showSignature=false", "-c", "core.hooksPath=/dev/null"]
# NET_TIMEOUT stays below the daemon's route deadline (grovylib/plugins.py ROUTE_TIMEOUT, 30s) so a hung network
# command is killed — freeing the write lock and the git slot — before the route gives the page a 504.
NET_TIMEOUT = 25             # seconds for a command that may touch the network (pull, push)
LOCAL_TIMEOUT = 10           # seconds for a local-only command (status)
OUT_MAX = 256 * 1024         # bytes read from one git command
DIRTY_MAX = 200              # changed files listed in a status
MSG_MAX = 500                # characters of a commit message from the request
OVERLEAF_HOSTS = ("git.overleaf.com",)   # the public Overleaf git bridge
BUSY_MAX = 4                 # status/pull/push running at once across all sessions

SCP_RE = re.compile(r"(?:[\w.-]+@)?([A-Za-z0-9][\w.-]*):(?!//)")          # user@host:path (scp style)
URL_RE = re.compile(r"(?:https?|ssh|git)://(?:[^@/\s]*@)?([A-Za-z0-9][\w.-]*)", re.I)
# Strip the `user:token@` userinfo from any URL in text git prints (an error, a push summary), so a token the user
# embedded in the remote URL can't reach the page. Modern git already redacts it, but old git may not, and nothing
# else sanitizes git's raw output. Matches a scheme://…@ up to the host.
USERINFO_RE = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^\s/@]*@", re.I)


def scrub_urls(text):
    """Remove `user:token@` from any `scheme://…@host` in `text` (git output may echo the remote URL)."""
    return USERINFO_RE.sub(r"\1", text)


def strip_userinfo(url):
    """A remote URL with its scheme and any `user:token@` removed, leaving host[:port]/path (or the string as-is for a
    local path). Used for display: never show a token someone put in the URL. Robust where a password contains the
    host substring (a plain `url.split(host)` isn't)."""
    s = re.sub(r"^[a-z][a-z0-9+.-]*://", "", url, flags=re.I)   # drop scheme
    return re.sub(r"^[^@/]*@", "", s)                           # drop userinfo before the first '/'


class OverleafError(Exception):
    status = 502


class NotFound(OverleafError):
    status = 404


class BadRequest(OverleafError):
    status = 400


class Unknown(LookupError):
    """No hook has said where the session works yet."""


def _env():
    """The daemon's environment without GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE (a stray one would point git at the wrong
    repository), with GIT_TERMINAL_PROMPT off. HOME and the credential environment are kept: that is where the user's
    git authentication lives, which is the whole point of this plugin."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
    return env


def git(cwd, *args, timeout=LOCAL_TIMEOUT, ok=(0,), strip=True):
    """Run git in cwd and return (code, text). git runs in its own process group and the deadline kills the whole
    group, so anything it started (ssh, an askpass, a credential helper) can't hold the output pipe open past it.
    stderr is merged into stdout (the page shows git's own message on a failure). Output is capped at OUT_MAX, and any
    `user:token@` in a URL it echoes is scrubbed. `strip=False` keeps leading/trailing bytes (porcelain -z: the first
    entry may start with a significant space)."""
    env = _env()
    try:
        p = subprocess.Popen(GIT + list(args), cwd=cwd, env=env, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as e:
        raise OverleafError(f"can't run git: {e}")

    def kill():
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
    timer = threading.Timer(timeout, kill)
    timer.start()
    try:
        out = p.stdout.read(OUT_MAX + 1)
        cut = len(out) > OUT_MAX
        if cut:
            kill()
            out = out[:OUT_MAX]
        code = p.wait()
        timed_out = not timer.is_alive() and not cut
    finally:
        timer.cancel()
        p.stdout.close()
    if timed_out:
        raise OverleafError(f"git {args[0]} took longer than {timeout}s and was stopped")
    text = scrub_urls(out.decode("utf-8", "replace"))
    if strip:
        text = text.strip()
    if code not in ok and not cut:
        raise OverleafError(text.strip()[:400] or f"git {args[0]} failed")
    return code, text


def one(cwd, *args, ok=(0,), timeout=LOCAL_TIMEOUT, strip=True):
    """git that returns just the text (stripped unless strip=False), raising on a non-ok exit."""
    return git(cwd, *args, ok=ok, timeout=timeout, strip=strip)[1]


def host_of(url):
    """The host part of a remote URL (https, ssh, git or scp style), or None."""
    url = (url or "").strip()
    m = URL_RE.match(url) or SCP_RE.match(url)
    return m.group(1) if m else None


def is_overleaf(host):
    return bool(host) and (host in OVERLEAF_HOSTS or host.endswith(".overleaf.com"))


def remote_info(cwd, branch):
    """(name, url, host, overleaf) of the remote the branch tracks, else origin, else the only remote; or None."""
    try:
        names = [n for n in one(cwd, "remote").split("\n") if n]
        tracked = (one(cwd, "config", "--get", f"branch.{branch}.remote", ok=(0, 1)).strip() if branch else "")
        name = next((n for n in (tracked, "origin") if n in names), None) or (names[0] if names else None)
        if not name:
            return None
        url = one(cwd, "remote", "get-url", "--", name).strip()   # applies url.<base>.insteadOf and the push URL's base
    except OverleafError:
        return None
    host = host_of(url)
    # Never hand the raw URL (it may carry a token someone embedded) to the page: scheme and userinfo stripped off.
    return {"name": name, "host": host, "url": strip_userinfo(url)[:200], "overleaf": is_overleaf(host)}


def ahead_behind(cwd, upstream):
    """(ahead, behind) of HEAD vs its upstream, from local refs (no fetch). None if there is no upstream."""
    if not upstream:
        return None, None
    try:
        out = one(cwd, "rev-list", "--left-right", "--count", "--end-of-options", f"{upstream}...HEAD")
    except OverleafError:
        return None, None
    parts = out.split()
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None, None
    behind, ahead = int(parts[0]), int(parts[1])
    return ahead, behind


WHO = threading.local()   # .user: whether the route or command running on this thread is the user's (the phone)


def repo_filters(cwd):
    """Whether the repository's own config (local or worktree scope) defines a filter, whose clean command `git
    status` would run (as plugins/git.py checks)."""
    found = one(cwd, "config", "-z", "--show-scope", "--get-regexp", r"^filter\.", ok=(0, 1), strip=False).split("\0")
    return any(scope not in ("global", "system") for scope in found[0:-1:2])


def dirty_files(cwd):
    """[{path, status}] of the working tree (untracked included), capped, and the total count. `status` is the two-
    letter porcelain code (e.g. ' M', '??', 'A ')."""
    # strip=False: a worktree-only change starts its porcelain entry with a space (" M path"); stripping the output
    # would eat that leading space and shift the first entry's columns, dropping it (and under-counting dirtiness).
    out = one(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=all", strip=False)
    entries, files, i = out.split("\0"), [], 0
    while i < len(entries):
        e = entries[i]
        i += 1
        if len(e) < 4 or e[2] != " ":
            continue
        code, path = e[:2], e[3:]
        if code[0] in "RC" or code[1] in "RC":   # a rename/copy is followed by its old path as its own entry
            i += 1
        files.append({"path": path, "status": code})
    files.sort(key=lambda f: f["path"].lower())
    return files[:DIRTY_MAX], len(files)


def clean_message(msg):
    """A commit message from the request: a single-line-safe string, capped, control characters (but newlines) out."""
    if msg is None:
        return None
    if not isinstance(msg, str):
        raise BadRequest("message must be text")
    msg = "".join(c for c in msg if c >= " " or c == "\n").strip()
    if len(msg) > MSG_MAX:
        raise BadRequest(f"the commit message is too long (over {MSG_MAX} characters)")
    return msg or None


def setup(grovy):

    def repo(session):
        """The session's folder if it is inside a git work tree, else None; raises for an unknown session, Unknown
        before any hook. Mirrors the git plugin's gate."""
        if not isinstance(session, str):
            raise LookupError
        d = grovy.session(session)
        if not d:
            raise LookupError
        cwd = (d.get("session") or {}).get("cwd")
        if not cwd:
            raise Unknown
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            return None
        return cwd if one(cwd, "rev-parse", "--is-inside-work-tree", ok=(0, 128)).strip() == "true" else None

    busy = threading.BoundedSemaphore(BUSY_MAX)
    # pull and push mutate the repository; serialize them so two taps (or a pull racing a push) can't fight over the
    # index or leave the tree half-updated. Status is read-only and runs outside this.
    write_lock = threading.Lock()

    def answer(fn):
        def run(request):
            args = request.body if request.method == "POST" else request.query
            WHO.user = getattr(getattr(request, "caller", None), "is_user", True)   # a route is the phone's
            if not isinstance(args, dict):
                return 400, {"error": "expected a JSON object"}
            if not busy.acquire(blocking=False):
                return 503, {"error": f"overleaf: {BUSY_MAX} git operations are still running: try again in a moment"}
            try:
                try:
                    cwd = repo(args.get("session"))
                except Unknown:
                    return {"repo": None}
                except LookupError:
                    return 404, {"error": "no such session"}
                if cwd is None:
                    return {"repo": False}
                return dict(fn(cwd, args), repo=True)
            except OverleafError as e:
                return e.status, {"error": f"overleaf: {e}"}
            finally:
                busy.release()
        return run

    def status_of(cwd):
        # For anyone but the user, `git status` never runs a filter of the repository's own config (a session could
        # have written one): the uncommitted files are then unknown (null), never guessed.
        if not getattr(WHO, "user", True) and repo_filters(cwd):
            files, total = None, None
        else:
            files, total = dirty_files(cwd)
        branch = one(cwd, "symbolic-ref", "--quiet", "--short", "HEAD", ok=(0, 1)).strip() or None
        upstream = (one(cwd, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}", ok=(0, 128)).strip()
                    if branch else "")
        upstream = upstream or None
        ahead, behind = ahead_behind(cwd, upstream)
        return {"branch": branch, "detached": branch is None, "upstream": upstream, "ahead": ahead, "behind": behind,
                "dirty": files, "dirty_count": total, "dirty_truncated": total is not None and total > len(files),
                "remote": remote_info(cwd, branch)}

    @grovy.route("GET", "status")
    @answer
    def status(cwd, args):
        return status_of(cwd)

    @grovy.route("POST", "pull")
    @answer
    def pull(cwd, args):
        with write_lock:
            # --ff-only: fetch, then fast-forward only. A divergent history fails here with git's own message rather
            # than starting a merge the phone can't finish; local uncommitted changes that would be overwritten also
            # make git refuse. Either way nothing is left half-done.
            code, out = git(cwd, "pull", "--ff-only", timeout=NET_TIMEOUT, ok=(0, 1, 128))
            st = status_of(cwd)
        if code != 0:
            return {"ok": False, "output": out or "git pull failed", "status": st}
        return {"ok": True, "output": out or "Already up to date.", "status": st}

    @grovy.route("POST", "push")
    @answer
    def push(cwd, args):
        message = clean_message(args.get("message")) or f"Update from grovy ({time.strftime('%Y-%m-%d %H:%M')})"
        with write_lock:
            steps = []
            # Stage everything, then commit only if there is something to commit (a clean tree with unpushed commits
            # just gets pushed). `commit` exits 1 with "nothing to commit" when staging changed nothing.
            one(cwd, "add", "-A")
            code, out = git(cwd, "commit", "-m", message, ok=(0, 1))
            if code == 0:
                steps.append(out.splitlines()[0] if out else "Committed.")
            elif "nothing to commit" in out.lower() or "no changes added" in out.lower():
                steps.append("Nothing to commit.")
            else:
                return {"ok": False, "output": out or "git commit failed", "status": status_of(cwd)}
            pcode, pout = git(cwd, "push", timeout=NET_TIMEOUT, ok=(0, 1, 128))
            st = status_of(cwd)
        steps.append(pout or ("Pushed." if pcode == 0 else "git push failed"))
        return {"ok": pcode == 0, "output": "\n".join(steps), "status": st}

    # ---- The same, as commands (docs/commands.md): `grovy overleaf get t1`, grovy.call("overleaf.pull", {session}).
    # Each runs the route's own function (a command's call has .query and .body = its arguments). Pull and push change
    # your working tree or publish it, with your credentials: yours alone, as with the git plugin. They invalidate
    # "git:SESSION" (the git plugin's reads, and this status, depend on it).
    def ol_args(props=None):
        return {"type": "object", "required": ["session"], "properties": dict(
            {"session": {"$ref": "grovy:session", "description": "the session whose folder is the repository"}},
            **(props or {}))}

    def syncs(fn):
        def run(call):
            try:
                return fn(call)
            finally:
                grovy.invalidate(f"git:{call.args['session']}", "doc")
        return run

    grovy.define("get", status, ol_args(), read=True, depends=["session:{session}", "git:{session}"],
                 caller_independent=True, every=5,
                 doc="The repository's branch, upstream, ahead/behind (as of the last fetch), uncommitted files and "
                     "remote (and whether it is Overleaf).")
    grovy.define("pull", syncs(pull), ol_args(), user_only=True,
                 doc="git pull --ff-only: fetch and fast-forward (never a merge commit). Yours alone.")
    grovy.define("push", syncs(push), ol_args({"message": {"type": "string", "maxLength": 2000,
                                                          "description": "the commit message (default: a dated one)"}}),
                 user_only=True,
                 doc="Stage everything, commit it (if anything changed), then git push. Yours alone.")
