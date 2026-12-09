"""grovy's built-in git plugin: read-only answers about the git repository a session works in, for extensions/git.js
(the ⋯ → Git graph, and branch names and commit hashes in Claude's replies turned into links), and one write: pushing
the current branch's commits, when the user taps Push and confirms; fetching, when they tap Fetch; and fast-forwarding
the current branch to its upstream, when they tap Pull and confirm.

Routes (behind grovy's login, called with grovy.api() from the page):
    POST /api/x/git/resolve  {session, names: [..]}  -> which names are branches, tags, commits or files of that repo
    GET  /api/x/git/graph?session=S[&ref=R][&limit=N] -> recent commits with parents and refs, HEAD, upstream, changes
    GET  /api/x/git/ahead?session=S                  -> HEAD's commits ahead of / behind origin/HEAD (origin's default)
    GET  /api/x/git/commit?session=S&hash=H          -> one commit: message, author, files changed, its diff (capped)
    GET  /api/x/git/file?session=S&path=P            -> the current contents of a file in that repo (capped)
    POST /api/x/git/push     {session, branch, head}  -> push that branch (at that commit) to its upstream, or to the
                                                        remote with the same name and set it as upstream; never forced
    POST /api/x/git/fetch    {session}                -> fetch the branch's remote and origin (remote-tracking refs only)
    POST /api/x/git/pull     {session, branch, head, onto} -> fast-forward that branch to its upstream, at that commit

Safety (docs/DESIGN.md, "Git", has the reasons): git only runs in the folder Claude last reported working in, never a
path from the request, with argument arrays. A ref from the request is used only if it is one of the repo's own ref
names, and a hash only if it is hexadecimal; both come after --end-of-options. That folder may hold a hostile repo:
nothing its config names is run (pager, fsmonitor, diff and textconv drivers, gpg, lazy fetch, its own clean filters).
Each command has a deadline that kills its whole process group, and its output is capped.
Push, fetch and pull are the exception: they run the user's own git config (credential helper, ssh), like plugins/overleaf.py, since
that is how it authenticates, but no repository hooks, and only after the user confirmed exactly that branch and commit.
A plugin of your own named git.py (~/.config/grovy/plugins/) replaces this one.
"""
import os
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time

# Settings a repository's own .git/config could use to make these read-only commands run a program: off.
# (Filter drivers, which `git status` runs, are switched off per repository: see changes().)
GIT = ["git", "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "color.ui=false",
       "-c", "log.showSignature=false", "-c", "i18n.logOutputEncoding=UTF-8"]
# git older than 2.44 has no GIT_NO_LAZY_FETCH: a commit's files and diff could fetch (running the remote's uploadpack)
# in a partial clone, so they are refused there; and `git status` is skipped (its --show-scope needs 2.26).
MIN_GIT = (2, 44)
TIMEOUT = 10                  # seconds per git command
PUSH_TIMEOUT = 25             # seconds for a push: below the daemon's 30s route deadline (grovylib/plugins.py)
OUT_MAX = 4 * 1024 * 1024     # bytes read from one git command
DIFF_MAX = 200 * 1024         # characters of diff sent to the page
FILE_MAX = 256 * 1024         # bytes of a file's contents sent to the page
FILES_MAX = 300               # files listed for one commit
NAMES_MAX = 200               # names in one resolve request
LIMIT_MAX = 400               # commits in one graph
OUTGOING_MAX = 20             # commits listed before a push
BUSY_MAX = 3                  # graphs and commits being read at once
HEX_RE = re.compile(r"[0-9a-f]{7,40}")
NAME_RE = re.compile(r"[A-Za-z0-9][\w./+-]{0,99}")
REF_KINDS = (("refs/heads/", "branch"), ("refs/remotes/", "remote"), ("refs/tags/", "tag"))
US = "\x1f"   # between for-each-ref fields (ref names can't contain control characters)


OLD_GIT = False   # set by setup(): git older than MIN_GIT
FETCH_EVERY = 60  # seconds between two fetches of one repository asked by anyone but the user (a session, a script)
WHO = threading.local()   # .user: whether the route or command running on this thread is the user's (the phone)


class GitError(Exception):
    status = 502


class NotFound(GitError):
    status = 404


class BadRequest(GitError):
    status = 400


class Conflict(GitError):
    status = 409


class Denied(GitError):
    status = 403


class Unknown(LookupError):
    pass


def _env():
    """The daemon's environment without GIT_* (a stray GIT_DIR would point every command at another repository).
    GIT_NO_LAZY_FETCH: in a partial clone, a missing object must not start a fetch (network, and the remote's
    uploadpack / sshCommand settings run). GIT_LITERAL_PATHSPECS: a path from the request (file lookups) is a literal
    path, never a glob or `:(magic)` pathspec."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_LITERAL_PATHSPECS="1",
               LC_ALL="C")
    return env


def git(cwd, *args, stdin=None, limit=OUT_MAX, ok=(0,), raw=False, timeout=None, prefix=None, env=None):
    """Run git in cwd; its output as text (at most `limit` bytes: the rest is dropped and git stopped).
    git runs in a process group of its own, and the deadline kills the whole group: anything git started (a filter,
    gpg, ssh) would otherwise hold the output pipe open past it. stderr goes to a file, so it can't fill a pipe that
    nobody reads while stdout is being read. raw=True: (bytes, whether they were cut at `limit`).
    prefix and env replace GIT and _env() (push uses its own: see push_git())."""
    env = env or _env()
    timeout = timeout or TIMEOUT
    with tempfile.TemporaryFile() as err:
        try:
            p = subprocess.Popen((prefix or GIT) + list(args), cwd=cwd, env=env, start_new_session=True,
                                 stdin=subprocess.PIPE if stdin else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=err)
        except OSError as e:
            raise GitError(f"can't run git: {e}")

        def kill():
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
        timer = threading.Timer(timeout, kill)
        timer.start()
        try:
            if stdin:
                try:   # small inputs only (a few KB of names): written before reading, which can't deadlock
                    p.stdin.write(stdin.encode())
                    p.stdin.close()
                except OSError:   # git exited early: its exit status says why
                    pass
            out = p.stdout.read(limit + 1)
            cut = len(out) > limit
            if cut:
                kill()
                out = out[:limit]
            code = p.wait()
            timed_out = not timer.is_alive() and not cut
        finally:
            timer.cancel()
            p.stdout.close()
        if timed_out:
            raise GitError(f"git {args[0]} took longer than {timeout}s")
        if code not in ok and not cut:
            err.seek(0)
            raise GitError(scrub_urls(err.read(4096).decode("utf-8", "replace")).strip()[:300] or f"git {args[0]} failed")
    return (out, cut) if raw else out.decode("utf-8", "replace")


# A `user:token@` in a URL git echoes (a failed push names the remote) never reaches the page.
USERINFO_RE = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^\s/@]*@", re.I)


def scrub_urls(text):
    return USERINFO_RE.sub(r"\1", text)


# Push talks to the network with the user's own git config (credential helper, ssh, url.insteadOf): that is how it
# authenticates. Repository hooks (pre-push) are off, and nothing waits on a terminal prompt.
# protocol.file.allow=never: a remote that is a local path (or file://) would run git-receive-pack in that other
# repository, with its hooks and config, which may have come in the same archive. Submodules aren't pushed along (each
# has a config of its own), and nothing is signed (gpg.program).
PUSH_GIT = ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "color.ui=false", "-c", "core.hooksPath=/dev/null",
            "-c", "protocol.file.allow=never", "-c", "push.recurseSubmodules=no", "-c", "push.gpgSign=false",
            "-c", "push.followTags=false", "-c", "push.pushOption="]   # one branch, and nothing asked of the server


# Fetch and pull: the same, plus no submodules fetched or checked out along (each has a config of its own) and no
# signature checks (gpg.program).
SYNC_GIT = PUSH_GIT + ["-c", "fetch.recurseSubmodules=false", "-c", "submodule.recurse=false",
                       "-c", "merge.verifySignatures=false"]
REMOTE_RE = re.compile(r"[A-Za-z0-9][\w.-]{0,99}")   # a remote name that can go in a refspec as it is


def _push_env():
    """The daemon's environment minus what points git at another repository; GIT_SSH_COMMAND, GIT_ASKPASS and the like
    stay (they may be how the user authenticates)."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                                                            "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR")}
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    return env


def count(cwd, *args):
    """`git rev-list --count ARGS` as an int, or None if git fails."""
    try:
        n = git(cwd, "rev-list", "--count", *args).strip()
    except GitError:
        return None
    return int(n) if n.isdigit() else None


def upstream_ref(cwd, branch):
    """The full ref of a local branch's upstream (refs/remotes/origin/main), or ""."""
    return git(cwd, "for-each-ref", "--format=%(upstream)", "--end-of-options", f"refs/heads/{branch}").strip()


def ahead_behind(cwd, branch):
    """(ahead, behind) of a local branch against its upstream, as of the last fetch; (None, None) if git fails."""
    try:
        up = upstream_ref(cwd, branch)
        if not up:
            return None, None
        parts = git(cwd, "rev-list", "--left-right", "--count", "--end-of-options", f"refs/heads/{branch}...{up}").split()
    except GitError:
        return None, None
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None, None
    return int(parts[0]), int(parts[1])   # left: only on the branch (ahead); right: only upstream


def default_branch(cwd):
    """The full ref of origin's default branch: what refs/remotes/origin/HEAD points to, else origin/main, else
    origin/master (a repository that was `git init`ed and then given a remote has no origin/HEAD; and `fetch --prune`
    after the default branch was renamed leaves it pointing at a branch that is gone); or None."""
    def there(full):
        return bool(git(cwd, "rev-parse", "-q", "--verify", "--end-of-options", full + "^{commit}", ok=(0, 1)).strip())
    to = git(cwd, "symbolic-ref", "-q", "--end-of-options", "refs/remotes/origin/HEAD", ok=(0, 1)).strip()
    if to.startswith("refs/remotes/origin/") and there(to):
        return to
    return next((f for f in ("refs/remotes/origin/main", "refs/remotes/origin/master") if there(f)), None)


def against_default(cwd):
    """How HEAD relates to origin's default branch, as of the last fetch: {base: "origin/main", ahead, behind}, or
    {base: None} when there is no such branch or no commit yet."""
    base = default_branch(cwd)
    if not base:
        return {"base": None}
    parts = git(cwd, "rev-list", "--left-right", "--count", "--end-of-options", f"HEAD...{base}", ok=(0, 128)).split()
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return {"base": None}   # 128: HEAD has no commit yet
    return {"base": base[len("refs/remotes/"):], "ahead": int(parts[0]), "behind": int(parts[1])}


class NoRemote(BadRequest):
    pass


# Settings in the repository's own config (local or worktree scope: what a cloned or unpacked .git/ brings) that would
# make a push run a program, or send it somewhere other than the remote's URL says: a push is refused while any is set.
# Set them in your global config instead (~/.gitconfig), which is yours.
# http.*: a proxy, a pinned address (curloptResolve) or sslVerify=false would hand the credential to someone else.
PUSH_UNSAFE_RE = re.compile(r"(core\.(sshcommand|askpass|gitproxy)|credential\..*|url\..*|protocol\..*|gpg\..*|http\..*"
                            r"|include\..*|includeif\..*|push\.pushoption"
                            r"|remote\..*\.(receivepack|uploadpack|vcs|proxy|pushurl|proxyauthmethod))")


def push_safety(cwd, what="push"):
    """Raise BadRequest if the repository's own config sets anything in PUSH_UNSAFE_RE. -z: "scope\0key\nvalue\0".
    Read with the push's own command and environment, so it sees the config the push will (GIT_CONFIG_GLOBAL too)."""
    found = git(cwd, "config", "-z", "--show-scope", "--list", prefix=PUSH_GIT, env=_push_env()).split("\0")
    for scope, entry in zip(found[0:-1:2], found[1::2]):
        key = entry.split("\n", 1)[0].lower()
        if scope not in ("global", "system", "command") and PUSH_UNSAFE_RE.fullmatch(key):
            raise BadRequest(f"the repository's own config sets {scrub_urls(key)[:80]}, which a {what} could run or "
                             f"redirect: {what} from the terminal")


def local_url(url):
    """Whether a remote URL is a path on this computer (or file://): pushing there runs git-receive-pack in that
    repository, with its hooks and config. Anything else is ssh, scp-style, http(s), git:// or a remote helper."""
    return url.startswith(("/", ".", "~", "file:")) or ("://" not in url and not SCP_RE.fullmatch(url))


def push_url(cwd, remote_name):
    """Where a push to that remote goes (url.insteadOf applied), without user name or password: shown before pushing.
    Raises BadRequest for a local one."""
    url = git(cwd, "remote", "get-url", "--push", "--", remote_name, prefix=PUSH_GIT, env=_push_env()).strip()
    if not url or local_url(url):
        raise BadRequest(f"{remote_name} is a folder on this computer: push from the terminal")
    return scrub_urls(url)[:300]


def push_target(cwd, branch):
    """(remote, destination ref, whether to set it as upstream) for pushing `branch`, or raise. Its upstream when that
    is a branch of the same name on a remote; else the branch's remote (or the one remote() would pick), to a branch of
    the same name, never onto another branch: `checkout -b fix origin/main` must not land fix on main.
    Read from the repo's config."""
    names = [n for n in git(cwd, "remote").split("\n") if n]
    if not names:
        raise NoRemote("this repository has no remote to push to")
    tracked = git(cwd, "config", "--get", f"branch.{branch}.remote", ok=(0, 1)).strip()
    merge = git(cwd, "config", "--get", f"branch.{branch}.merge", ok=(0, 1)).strip()
    if tracked in names and merge == f"refs/heads/{branch}":
        return tracked, merge, False
    name = tracked if tracked in names else "origin" if "origin" in names else names[0] if len(names) == 1 else None
    if not name:
        raise BadRequest("this branch has no upstream, and there is no origin to push it to")
    return name, f"refs/heads/{branch}", True


def refs(cwd):
    """{full ref name: {name, kind, hash, upstream?}} for branches, remote branches and tags (peeled).
    No ahead/behind here: that walks history for every branch with an upstream (see track())."""
    out = git(cwd, "for-each-ref", "--format=" + US.join(["%(refname)", "%(objectname)", "%(*objectname)",
                                                          "%(upstream:short)"]), "refs/heads", "refs/remotes", "refs/tags")
    found = {}
    for line in out.split("\n"):   # not splitlines(): it also splits on \x1c-\x1e and \x85
        parts = line.split(US)
        if len(parts) != 4:
            continue
        full, obj, peeled, up = parts
        for prefix, kind in REF_KINDS:
            if full.startswith(prefix):
                name = full[len(prefix):]
                if kind == "remote" and name.endswith("/HEAD"):
                    break
                r = {"name": name, "kind": kind, "hash": peeled or obj}
                if up:
                    r["upstream"] = up
                found[full] = r
                break
    return found


def track(cwd, full):
    """"ahead 1, behind 2" (or "") for one local branch against its upstream."""
    return git(cwd, "for-each-ref", "--format=%(upstream:track,nobracket)", "--end-of-options", full).strip()


def head(cwd):
    """(hash or None, branch name or None): None hash in a repo with no commit yet; None branch when detached."""
    h = git(cwd, "rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1)).strip() or None
    b = git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD", ok=(0, 1)).strip() or None
    return h, b


def file_names(names):
    """Of `names`, the ones that could be a file path (relative to the folder git runs in): not absolute, no `..`
    segment, no control character (a NUL would make subprocess raise, and newlines don't belong in a name), non-empty.
    (NAME_RE lets through a mid-string `..`, which must never reach a pathspec or a path join.)"""
    return [n for n in dict.fromkeys(names)
            if isinstance(n, str) and n and not n.startswith("/") and ".." not in n.split("/")
            and not any(c < " " for c in n)]


def files_in(cwd, names):
    """Of `names`, those that name a regular file in the repo (tracked, or untracked and not ignored), as a set.
    Directories, ignored files and absent paths are left out. One `ls-files` for the whole batch; a name counts only
    if it comes back verbatim (a directory lists its contents, never itself, so it never does). Paths are relative to
    cwd on both sides (the folder Claude works in), so a name Claude wrote relative to its cwd matches."""
    want = file_names(names)
    if not want:
        return set()
    # -z: NUL-separated, unquoted (no core.quotePath). `--` keeps the names as pathspecs, never options; they start
    # with an alphanumeric (NAME_RE), so none is pathspec magic. --exclude-standard drops ignored files (secrets).
    out = git(cwd, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *want)
    have = {p for p in out.split("\0") if p}
    return {n for n in want if n in have}


def commits_of(cwd, hexes):
    """{hex: full hash} for the names that are (unambiguous) commits. One `cat-file --batch-check` for all of them."""
    if not hexes:
        return {}
    out = git(cwd, "cat-file", "--batch-check=%(objectname) %(objecttype)",
              stdin="".join(x + "^{commit}\n" for x in hexes))
    found = {}
    for x, line in zip(hexes, out.splitlines()):
        parts = line.split()
        if len(parts) == 2 and parts[1] == "commit" and HEX_RE.fullmatch(parts[0]) and parts[0].startswith(x):
            found[x] = parts[0]
    return found


SCP_RE = re.compile(r"(?:[\w.-]+@)?([A-Za-z0-9][\w.-]*):(?!//)([^\s?#]+)")       # user@host:path (scp style)
URL_RE = re.compile(r"(https?|ssh|git)://(?:[^@/\s]*@)?([A-Za-z0-9][\w.-]*)(:\d{1,5})?/([^\s?#]+)", re.I)
HOST_RE = re.compile(r"[A-Za-z0-9][\w.-]*\.[A-Za-z]{2,}")   # a dotted name: "localhost" or a bare alias has no web page


def web_url(url):
    """The web page of a remote, or None: https://HOST/PATH for ssh, scp-style and git:// remotes, the same scheme for
    http(s) ones, without the user name or password and without ".git". Local paths and file:// give None."""
    m, port = URL_RE.fullmatch(url.strip()), ""
    if m:
        scheme, host, path = m.group(1).lower(), m.group(2), m.group(4)
        port = m.group(3) or "" if scheme.startswith("http") else ""   # an ssh port says nothing about the web one
    else:
        m = SCP_RE.fullmatch(url.strip())
        if not m or "/" in m.group(1):
            return None
        scheme, host, path = "ssh", m.group(1), m.group(2)
    path = path.strip("/")
    path = path[:-4] if path.endswith(".git") else path
    if not HOST_RE.fullmatch(host) or not path or ".." in path.split("/"):
        return None
    return f"{'http' if scheme == 'http' else 'https'}://{host}{port}/{path}"


def remote(cwd, branch):
    """(name, web page) of the remote the current branch tracks, else of origin, else of the only remote; or None."""
    try:
        names = [n for n in git(cwd, "remote").split("\n") if n]
        tracked = git(cwd, "config", "--get", f"branch.{branch}.remote", ok=(0, 1)).strip() if branch else ""
        name = next((n for n in (tracked, "origin") if n in names), None) or (names[0] if len(names) == 1 else None)
        # get-url applies url.<base>.insteadOf
        page = web_url(git(cwd, "remote", "get-url", "--", name).strip()) if name else None
    except GitError:
        return None
    return {"name": name, "url": page} if page else None


def push_state(cwd, branch, local):
    """What the page needs for its Push button, or {} when git fails (the graph still shows): how many commits the
    current branch has that the branch Push would update lacks (`ahead`, as of the last fetch; `behind` the other way),
    or, when that branch isn't its upstream yet, that no remote branch has (`unpushed`); the newest of them
    (`outgoing`, at most OUTGOING_MAX); where Push would send them (`push_to`), or why it can't (`push_error`; none
    for a repository without a remote, which has nowhere to push and nothing to say about it)."""
    if not local:
        return {}
    full = f"refs/heads/{branch}"
    try:
        try:
            remote_name, dest, new = push_target(cwd, branch)
        except NoRemote:
            return {}
        except BadRequest as e:
            remote_name, new, st = None, not local.get("upstream"), {"push_to": None, "push_error": str(e)}
        if remote_name:
            try:
                push_safety(cwd)
                st = {"push_to": f"{remote_name}/{dest[len('refs/heads/'):]}", "push_url": push_url(cwd, remote_name),
                      "sets_upstream": new}
            except BadRequest as e:
                st = {"push_to": None, "push_error": str(e)}
        n = None
        if not new:
            ahead, behind = ahead_behind(cwd, branch)
            if ahead is not None:   # None: the upstream isn't fetched (a single-branch clone) or is gone: count below
                st.update(ahead=ahead, behind=behind)
                n, other = ahead, ["--not", upstream_ref(cwd, branch)]
        if n is None:
            n = st["unpushed"] = count(cwd, full, "--not", "--remotes")
            other = ["--not", "--remotes"]
        if n:
            # no --end-of-options (it would make --not a revision): `full` starts with refs/, never an option
            st["outgoing"] = parse_log(git(cwd, "log", "-z", f"--max-count={OUTGOING_MAX}", LOG_FORMAT, full, *other,
                                           "--"))
    except GitError:
        return {}
    return st


def repo_filters(cwd):
    """Whether the repository's own config (local or worktree scope) defines a filter, whose clean or smudge command
    `git status` or a checkout would run. -z: "scope\0key\nvalue\0" per entry; only the scopes are looked at."""
    found = git(cwd, "config", "-z", "--show-scope", "--get-regexp", r"^filter\.", ok=(0, 1)).split("\0")
    return any(scope not in ("global", "system") for scope in found[0:-1:2])


def fetched_at(cwd):
    """When this repository last fetched (FETCH_HEAD's time, epoch seconds), or None. Each linked worktree has a
    FETCH_HEAD of its own, while the remote-tracking refs a fetch updates are shared: the newest of them all counts."""
    try:
        common = git(cwd, "rev-parse", "--git-common-dir").strip()
    except GitError:
        return None
    if not common:
        return None
    common = os.path.join(cwd, common)
    paths = [os.path.join(common, "FETCH_HEAD")]
    try:
        wt = os.path.join(common, "worktrees")
        paths += [os.path.join(wt, n, "FETCH_HEAD") for n in os.listdir(wt)[:200]]
    except OSError:
        pass
    times = []
    for p in paths:
        try:
            times.append(int(os.stat(p).st_mtime))
        except OSError:
            pass
    return max(times, default=None)


def fetch_remotes(cwd, branch):
    """The remotes Fetch updates: the current branch's (its upstream), and origin (the top bar's chip compares with
    origin's default branch). Only names that fit a refspec as they are."""
    names = [n for n in git(cwd, "remote").split("\n") if n]
    tracked = git(cwd, "config", "--get", f"branch.{branch}.remote", ok=(0, 1)).strip() if branch else ""
    return [n for n in dict.fromkeys((tracked, "origin")) if n in names and REMOTE_RE.fullmatch(n)]


def can_fetch(cwd, branch):
    try:
        return bool(fetch_remotes(cwd, branch))
    except GitError:
        return False


def pull_state(cwd, branch, local):
    """What the page needs for its Pull button: when the current branch is behind its upstream (as of the last fetch)
    and has nothing of its own on top, the commits a fast-forward would bring (`incoming`, newest OUTGOING_MAX),
    how many (`incoming_n`) and the commit it would move to (`pull_onto`). {} otherwise, or when git fails."""
    if not local or not local.get("upstream"):
        return {}
    try:
        up = upstream_ref(cwd, branch)
        ahead, behind = ahead_behind(cwd, branch)
        if not up or ahead != 0 or not behind:
            return {}
        onto = git(cwd, "rev-parse", "--verify", "--end-of-options", up + "^{commit}").strip()
        return {"incoming_n": behind, "pull_onto": onto, "pull_from": local["upstream"],
                "incoming": parse_log(git(cwd, "log", "-z", f"--max-count={OUTGOING_MAX}", LOG_FORMAT,
                                          f"refs/heads/{branch}..{up}", "--"))}
    except GitError:
        return {}


def changes(cwd):
    """Files changed in the working tree (untracked included), or None: when git status fails or is too slow, or when
    the repository's own config defines a filter. git status runs the clean filter of files whose attributes name one,
    and a filter from the repo's own config (local or worktree scope: what a cloned or unpacked .git/ can bring) would
    be run by the daemon. Switching such filters off one by one proved fragile (names with odd characters slipped
    through), so any filter there means no count: fail closed. The user's global filters, such as git-lfs, don't
    count. Submodules are not looked into (their configs would bring theirs)."""
    if OLD_GIT:
        return None
    try:
        if repo_filters(cwd):
            return None
        out = git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=all")
    except GitError:
        return None
    # -z: a rename or copy (R or C) is followed by its old path as an entry of its own
    entries, n, i = out.split("\0"), 0, 0
    while i < len(entries):
        e = entries[i]
        i += 1
        if len(e) > 3 and e[2] == " ":
            n += 1
            if e[0] in "RC" or e[1] in "RC":
                i += 1
    return n


# With -z, commits are separated by NUL too: the output is 5 NUL-separated fields per commit, and NUL is the one byte
# no commit message, name or ref can contain.
LOG_FORMAT = "--format=%H%x00%P%x00%an%x00%at%x00%s"


def parse_log(out):
    f = out.split("\0")
    return [{"h": h, "p": p.split(), "a": a, "t": int(t) if t.isdigit() else 0, "s": s}
            for h, p, a, t, s in (f[i:i + 5] for i in range(0, len(f) - 4, 5)) if HEX_RE.fullmatch(h)]


def numstat(out):
    """`--numstat -z` output -> [{path, add, del, from?}]. Each entry is "ADD\\tDEL\\tPATH\\0", or for a rename
    "ADD\\tDEL\\t\\0OLD\\0NEW\\0". ADD and DEL are "-" for a binary file (None here)."""
    tokens, files, i = out.split("\0"), [], 0
    while i < len(tokens):
        parts = tokens[i].lstrip("\n").split("\t", 2)
        i += 1
        if len(parts) != 3:
            continue
        add, rm, path = parts
        f = {"path": path, "add": int(add) if add.isdigit() else None, "del": int(rm) if rm.isdigit() else None}
        if path == "" and i + 1 < len(tokens):
            f["from"], f["path"] = tokens[i], tokens[i + 1]
            i += 2
        files.append(f)
    return files


def setup(grovy):
    global OLD_GIT
    try:
        v = re.search(r"(\d+)\.(\d+)", git(".", "version"))
        OLD_GIT = not v or (int(v.group(1)), int(v.group(2))) < MIN_GIT
    except GitError:
        OLD_GIT = True
    if OLD_GIT:
        grovy.log(f"git older than {'.'.join(map(str, MIN_GIT))}: no changed-file count, no commit details")

    def repo(session):
        """The session's folder if it is inside a git repository, else None. Raises for an unknown session."""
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
        # exit 128 (or "false", inside .git): not a work tree. Any other failure (a timeout, no git) is an error for
        # the page to show, not "no repository".
        return cwd if git(cwd, "rev-parse", "--is-inside-work-tree", ok=(0, 128)).strip() == "true" else None

    # The graph and a commit can take seconds each on a big repo, and every route holds one of the daemon's 8 plugin
    # route slots (shared by all plugins) until it ends, even after the page has given up on it. At most BUSY_MAX of
    # them run at once, so repeated taps can't take every slot from resolve and the user's own plugins.
    busy = threading.BoundedSemaphore(BUSY_MAX)
    others, others_lock = [0], threading.Lock()   # how many of `busy` callers other than the user hold

    def answer(fn, heavy=False):
        def run(request):
            args = request.body if request.method == "POST" else request.query
            # a route is the phone's (behind the login); a command says who calls
            WHO.user = getattr(getattr(request, "caller", None), "is_user", True)
            if not isinstance(args, dict):
                return 400, {"error": "expected a JSON object"}
            other = heavy and not WHO.user
            if heavy:   # anyone but the user holds at most BUSY_MAX - 1 of them: the phone always has one
                with others_lock:
                    if other and others[0] >= BUSY_MAX - 1:
                        return 503, {"error": f"git: {BUSY_MAX - 1} git views are still being read for others: "
                                              "try again in a moment"}
                    if not busy.acquire(blocking=False):
                        return 503, {"error": f"git: {BUSY_MAX} git views are still being read: try again in a moment"}
                    others[0] += other
            try:
                try:
                    cwd = repo(args.get("session"))
                except Unknown:   # no hook has said where it works yet: unknown, not "no repository"
                    return {"repo": None}
                except LookupError:
                    return 404, {"error": "no such session"}
                if cwd is None:
                    return {"repo": False}
                return dict(fn(cwd, args), repo=True)
            except GitError as e:
                return e.status, {"error": f"git: {e}"}
            finally:
                if heavy:
                    with others_lock:
                        others[0] -= other
                        busy.release()
        return run

    @grovy.route("POST", "resolve")
    @answer
    def resolve(cwd, args):
        names = args.get("names")
        if not isinstance(names, list):
            raise BadRequest("names must be a list")
        names = list(dict.fromkeys(n for n in names[:NAMES_MAX] if isinstance(n, str) and NAME_RE.fullmatch(n)))
        by_name = {}
        for full, r in refs(cwd).items():   # a local branch wins over a tag or a remote branch of the same name
            if r["name"] not in by_name or r["kind"] == "branch":
                by_name[r["name"]] = dict(r, ref=full)
        found = {n: {"kind": by_name[n]["kind"], "hash": by_name[n]["hash"], "ref": by_name[n]["ref"]}
                 for n in names if n in by_name}
        hexes = [n for n in names if n not in found and HEX_RE.fullmatch(n) and re.search("[a-f]", n)]
        for n, full in commits_of(cwd, hexes).items():
            found[n] = {"kind": "commit", "hash": full}
        # Anything left that names a file in the repo (a ref of the same name wins: it was found above).
        for n in files_in(cwd, [n for n in names if n not in found]):
            found[n] = {"kind": "file", "path": n}
        return {"found": found}

    @grovy.route("GET", "file")
    @answer
    def file(cwd, args):
        path = args.get("path") or ""
        if not isinstance(path, str) or not file_names([path]):
            raise BadRequest("bad path")
        if not files_in(cwd, [path]):   # tracked or untracked-not-ignored: never an ignored file (a secret), a path
            raise NotFound(f"no such file in the repository: {path[:100]}")   # outside the repo, or a directory
        # files_in gated the NAME; the bytes must come from that same file. A symlink anywhere in the path would
        # redirect the read to another file (an ignored `.env`, something under `.git/`, or outside the tree), all of
        # which the gate exists to exclude. So resolve cwd's own links once, join the (relative, `..`-free) path to it,
        # and require no further resolution: realpath(full) == full means no component of the path is a symlink, and
        # (since full is base + path) that it stays inside the repository.
        base = os.path.realpath(cwd)
        full = os.path.join(base, path)
        if os.path.realpath(full) != full:
            raise NotFound(f"no such file in the repository: {path[:100]}")
        # grovy's own settings or state (GROVY_HOME kept in a repository a session works in: peers.json's tokens, the
        # login token) are the user's alone: no one else reads them through the session's folder either
        if not getattr(WHO, "user", True) and grovy.protected(full):
            raise Denied(f"{path[:100]} is in grovy's own folders: only you can read it")
        # O_NOFOLLOW (the final component can't be swapped for a symlink between the check and here) and a regular-file
        # check on the open fd (never a FIFO, device or directory: O_NONBLOCK also keeps the open from blocking on one).
        try:
            fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            raise NotFound(f"no such file in the repository: {path[:100]}")
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise NotFound(f"no such file in the repository: {path[:100]}")
            size = st.st_size
            chunks, remaining = [], FILE_MAX + 1   # one os.read can return short even for a regular file: loop
            while remaining > 0:
                chunk = os.read(fd, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
        except OSError as e:
            raise GitError(f"can't read the file: {e}")
        finally:
            os.close(fd)
        cut = len(data) > FILE_MAX
        data = data[:FILE_MAX]
        # The whole file, as a download (a binary one isn't shown, a long one is cut): offered only for a file that
        # passed the gates above, and served from disk by grovyd (grovy.download), streamed, whatever its size.
        dl = grovy.download(full, name=os.path.basename(path), session=args.get("session"))
        if b"\0" in data:   # binary: don't dump it into the page
            return {"path": path, "binary": True, "size": size, "download": dl}
        text = data.decode("utf-8", "replace")
        if cut:
            text = text.rstrip("�")   # don't end on half a character
        return {"path": path, "text": text, "truncated": cut, "size": size, "download": dl}

    @grovy.route("GET", "graph")
    @lambda fn: answer(fn, heavy=True)
    def graph(cwd, args):
        started = time.monotonic()
        try:
            limit = max(1, min(LIMIT_MAX, int(args.get("limit") or 80)))
        except ValueError:
            limit = 80
        all_refs = refs(cwd)
        h, branch = head(cwd)
        ref = args.get("ref") or ""
        if ref and ref not in all_refs:   # only the repo's own ref names, never a revision expression
            raise NotFound(f"no such branch or tag: {ref[:100]}")
        if h is None and not all_refs:
            commits = []
        else:
            what = [ref] if ref else ["--branches", "--remotes", "--tags"] + (["HEAD"] if h else [])
            # --end-of-options can't come before --branches & co, so they come first and only `ref` after it
            pre = what if not ref else []
            post = ["--end-of-options", ref] if ref else []
            commits = parse_log(git(cwd, "log", "-z", "--topo-order", f"--max-count={limit}", LOG_FORMAT, *pre, *post,
                                    "--"))
        labels = {}
        for full, r in all_refs.items():
            labels.setdefault(r["hash"], []).append({"name": r["name"], "kind": r["kind"], "ref": full})
        shown = {c["h"] for c in commits}
        local = all_refs.get(f"refs/heads/{branch}") if branch else None
        return {"head": h, "branch": branch, "ref": ref or None, "limit": limit, "commits": commits,
                "refs": {k: v for k, v in labels.items() if k in shown},
                "branches": sorted({r["name"]: {"name": r["name"], "kind": r["kind"], "ref": f}
                                    for f, r in all_refs.items() if r["kind"] != "tag"}.values(),
                                   key=lambda r: (r["kind"] != "branch", r["name"])),
                "upstream": local.get("upstream") if local else None,
                "track": track(cwd, f"refs/heads/{branch}") if local and local.get("upstream") else None,
                # skipped, like the changed-file count, when the rest already took long (the route has 30s)
                **(push_state(cwd, branch, local) if time.monotonic() - started < TIMEOUT else {}),
                **(pull_state(cwd, branch, local) if time.monotonic() - started < TIMEOUT else {}),
                "can_fetch": can_fetch(cwd, branch), "fetched": fetched_at(cwd),
                # status is the slowest part on a big tree: skipped when the rest took long (the route has 30s)
                "changes": changes(cwd) if time.monotonic() - started < TIMEOUT else None,
                "remote": remote(cwd, branch)}

    @grovy.route("GET", "ahead")
    @lambda fn: answer(fn, heavy=True)   # the count walks both sides: seconds on a big repo far behind origin
    def ahead(cwd, args):
        h, branch = head(cwd)
        return dict(against_default(cwd), head=h, branch=branch, fetched=fetched_at(cwd))

    # Two taps, or two pages, must not push, fetch or pull at once.
    push_lock = threading.Lock()
    other_fetch_at, other_fetch_at_lock = {}, threading.Lock()   # repository -> when someone else's fetch started

    @grovy.route("POST", "push")
    @lambda fn: answer(fn, heavy=True)
    def push(cwd, args):
        started = time.monotonic()
        branch, want, to, url = (args.get(k) for k in ("branch", "head", "to", "url"))
        if not all(isinstance(x, str) for x in (branch, want, to, url)) or not HEX_RE.fullmatch(want):
            raise BadRequest("branch, head, to and url are required")
        if not push_lock.acquire(blocking=False):
            raise GitError("a push is already running")
        try:
            # What the user confirmed: this branch, checked out, at this commit. Anything else (Claude committed or
            # switched branch since the page was drawn) is refused, so they can look again.
            h, current = head(cwd)
            if current != branch or h != want:
                raise BadRequest("the branch has changed since you looked: reopen Git and check again")
            remote_name, dest, new = push_target(cwd, branch)
            push_safety(cwd)
            # ... and to where they were shown it would go (Claude may have changed the remote's URL since)
            if f"{remote_name}/{dest[len('refs/heads/'):]}" != to or push_url(cwd, remote_name) != url:
                raise BadRequest("where this would push has changed since you looked: reopen Git and check again")
            # Exactly the confirmed commit is pushed, even if Claude commits meanwhile. --end-of-options: a remote name
            # from the repo's config is never an option. No --force of any kind: a remote that moved on rejects the
            # push, with git's own message.
            git(cwd, "push", "--end-of-options", remote_name, f"{h}:{dest}",
                timeout=max(1, PUSH_TIMEOUT - (time.monotonic() - started)), prefix=PUSH_GIT, env=_push_env(), limit=64 * 1024)
            if new:   # what `push -u` does, without pushing whatever the branch points at by then
                git(cwd, "config", f"branch.{branch}.remote", remote_name)
                git(cwd, "config", f"branch.{branch}.merge", dest)
        finally:
            push_lock.release()
        return {"ok": True, "remote": remote_name, "dest": dest[len("refs/heads/"):]}

    @grovy.route("POST", "fetch")
    @lambda fn: answer(fn, heavy=True)
    def fetch(cwd, args):
        started = time.monotonic()
        # One push, fetch or pull at a time (two fetches --prune race on the refs; a pull checks the upstream it was
        # shown). A fetch anyone but the user asks for: a repository (its common git dir, whichever folder of it)
        # at most every FETCH_EVERY s, counted from when one actually starts, so a session fetching in a loop rarely
        # holds the lock when you tap Push or Pull.
        user = getattr(WHO, "user", True)
        key = None if user else os.path.realpath(os.path.join(cwd, git(cwd, "rev-parse", "--git-common-dir").strip()))
        if not push_lock.acquire(blocking=False):
            raise GitError("a push, fetch or pull is already running")
        try:
            if key is not None:
                with other_fetch_at_lock:
                    last = other_fetch_at.get(key)
                    if last is not None and time.monotonic() - last < FETCH_EVERY:
                        raise Conflict(f"fetched {int(time.monotonic() - last)}s ago: fetch again in "
                                       f"{int(FETCH_EVERY - (time.monotonic() - last)) + 1}s")
                    other_fetch_at[key] = time.monotonic()
            names = fetch_remotes(cwd, head(cwd)[1])
            if not names:
                raise BadRequest("this repository has no remote to fetch from")
            push_safety(cwd, "fetch")
            for name in names:   # each checked first: a fetch from a folder runs git-upload-pack in that repository
                url = git(cwd, "remote", "get-url", "--", name, prefix=SYNC_GIT, env=_push_env()).strip()
                if not url or local_url(url):
                    raise BadRequest(f"{name} is a folder on this computer: fetch from the terminal")
            for name in names:
                # An explicit refspec, and --refmap= so the repository's own remote.NAME.fetch maps nothing: only
                # refs/remotes/NAME/ is written, never a local branch. --prune within that refspec only.
                git(cwd, "fetch", "--quiet", "--prune", "--no-recurse-submodules", "--refmap=", "--end-of-options",
                    name, f"+refs/heads/*:refs/remotes/{name}/*",
                    timeout=max(1, PUSH_TIMEOUT - (time.monotonic() - started)), prefix=SYNC_GIT, env=_push_env(),
                    limit=64 * 1024)
        finally:
            push_lock.release()
        return {"ok": True, "remotes": names}

    @grovy.route("POST", "pull")
    @lambda fn: answer(fn, heavy=True)
    def pull(cwd, args):
        branch, want, onto = (args.get(k) for k in ("branch", "head", "onto"))
        if not (all(isinstance(x, str) for x in (branch, want, onto)) and HEX_RE.fullmatch(want)
                and HEX_RE.fullmatch(onto)):
            raise BadRequest("branch, head and onto are required")
        if not push_lock.acquire(blocking=False):
            raise GitError("a push, fetch or pull is already running")
        try:
            # What the user confirmed: this branch, checked out at this commit, moving to exactly this one, which is
            # still its upstream's tip, with nothing of the branch's own on top (a fast-forward: nothing is lost).
            h, current = head(cwd)
            if current != branch or h != want:
                raise BadRequest("the branch has changed since you looked: reopen Git and check again")
            up = upstream_ref(cwd, branch)
            tip = git(cwd, "rev-parse", "-q", "--verify", "--end-of-options", up + "^{commit}", ok=(0, 1)).strip() if up else ""
            if not tip or tip != onto:
                raise BadRequest("the upstream has changed since you looked: reopen Git and check again")
            if count(cwd, onto, "--not", h) is None or count(cwd, h, "--not", onto) != 0:
                raise BadRequest("this branch has commits of its own, so it can't be fast-forwarded: ask Claude to rebase")
            # A checkout runs the smudge filters that attributes name: none from the repository's own config.
            if repo_filters(cwd):
                raise BadRequest("the repository's own config defines a filter, which a checkout would run: "
                                 "pull from the terminal")
            # Refuses, with git's reason, if it would overwrite a file changed in the working tree. No hooks.
            git(cwd, "merge", "--ff-only", "--quiet", "--end-of-options", onto, timeout=PUSH_TIMEOUT, prefix=SYNC_GIT,
                env=_push_env(), limit=64 * 1024)
        finally:
            push_lock.release()
        return {"ok": True, "head": onto}

    @grovy.route("GET", "commit")
    @lambda fn: answer(fn, heavy=True)
    def commit(cwd, args):
        if OLD_GIT:
            raise GitError(f"showing a commit needs git {'.'.join(map(str, MIN_GIT))} or newer")
        x = args.get("hash") or ""
        full = commits_of(cwd, [x]).get(x) if HEX_RE.fullmatch(x) else None
        if not full:
            raise NotFound(f"no such commit: {x[:40]}")
        meta = git(cwd, "show", "--no-patch", "--format=%H%x00%P%x00%an%x00%at%x00%s%x00%b",
                   "--end-of-options", full).rstrip("\n").split("\0", 5)
        if len(meta) != 6:
            raise GitError("unexpected output from git show")
        # --submodule=short: with diff.submodule=diff, git would diff inside the submodule, with that submodule's own
        # config (its diff.external included) and without these options
        diff_opts = ["--no-ext-diff", "--no-textconv", "--submodule=short", "--diff-merges=first-parent", "-M",
                     "--format="]
        files = numstat(git(cwd, "show", "--numstat", "-z", *diff_opts, "--end-of-options", full))
        diff, cut = git(cwd, "show", "--patch", *diff_opts, "--end-of-options", full, limit=DIFF_MAX, raw=True)
        diff = diff.decode("utf-8", "replace")
        if cut:   # don't end on half a character
            diff = diff.rstrip("\ufffd")
        labels = [{"name": r["name"], "kind": r["kind"], "ref": f} for f, r in refs(cwd).items() if r["hash"] == full]
        return {"h": meta[0], "p": meta[1].split(), "a": meta[2], "t": int(meta[3]) if meta[3].isdigit() else 0,
                "s": meta[4], "body": meta[5].strip(),
                "refs": labels, "files": files[:FILES_MAX], "more_files": max(0, len(files) - FILES_MAX),
                "diff": diff, "truncated": cut}

    # ---- The same, as commands (docs/commands.md): `grovy git graph get t1`, grovy.call("git.graph.get", {..}).
    # Each runs the route's own function (a command's call has .query and .body = its arguments), so the two can't
    # drift apart; the answers are the routes' ({"repo": None} before any hook said where it works, {"repo": False}
    # outside a repository). Reads depend on "git:SESSION", which push, fetch and pull invalidate.
    def args(props=None, required=("session",)):
        return {"type": "object", "required": list(required), "properties": dict(
            {"session": {"$ref": "grovy:session", "description": "the session whose folder is the repository"}},
            **(props or {}))}

    text = lambda n, d: {"type": "string", "maxLength": n, "description": d}  # noqa: E731
    sha = text(40, "a commit hash, as the graph showed it")
    # session:S is touched at every hook event: a watch over these is recomputed at most every 5 s
    read = dict(read=True, depends=["session:{session}", "git:{session}"], caller_independent=True, every=5)

    def writes(fn):   # a write: watches over this repository's reads are recomputed after it, whatever happened
        def run(call):
            try:
                return fn(call)
            finally:
                grovy.invalidate(f"git:{call.args['session']}")
        return run

    grovy.define("link.get", resolve, args({"names": {"type": "array", "maxItems": 1000, "items": text(
        200, "a branch, tag, commit hash or file name")}}, ("session", "names")), **read,
        doc="Which of these names are branches, tags, commits or files of the session's repository (what links in "
            "replies are made from). Ref names and hex only: never a revision expression.")
    grovy.define("file.get", file, args({"path": text(4096, "relative to the repository's top")}, ("session", "path")),
                 **dict(read, volatile=["download"]),
                 doc=f"A tracked (or untracked, not ignored) file's current contents (at most {FILE_MAX // 1024} KB), "
                     "and a download URL for all of it. Never a file through a symlink.")
    grovy.define("graph.get", graph, args({
        "ref": text(255, "only this branch or tag's history (one of the repository's own ref names)"),
        "limit": {"type": "integer", "minimum": 1, "default": 80,
                  "description": f"commits shown (at most {LIMIT_MAX})"}}), **read,
        doc="Recent commits with parents and refs, HEAD, its upstream, what a push or pull would do, uncommitted "
            "changes and the remote (the ⋯ → Git graph).")
    grovy.define("ahead.get", ahead, args(), **read,
                 doc="HEAD's commits ahead of and behind origin's default branch (as of the last fetch).")
    grovy.define("commit.get", commit, args({"hash": sha}, ("session", "hash")), **read,
                 doc="One commit: message, author, the files it changed and its diff (capped).")
    grovy.define("push", writes(push), args({
        "branch": text(255, "the branch, checked out"), "head": sha,
        "to": text(512, "REMOTE/BRANCH it goes to, as the graph showed it (push_to)"),
        "url": text(4096, "the remote's URL, as the graph showed it (push_url)")},
        ("session", "branch", "head", "to", "url")), user_only=True,
        doc="Push the branch, at exactly that commit, to where the graph showed it would go (never forced; no "
            "hooks). Refused if any of it changed since. Yours alone: it publishes with your credentials.")
    grovy.define("fetch", writes(fetch), args(),
                 doc="Fetch the branch's remote and origin: remote-tracking refs only, never a local branch.")
    grovy.define("pull", writes(pull), args({
        "branch": text(255, "the branch, checked out"), "head": sha,
        "onto": text(40, "its upstream's tip, as the graph showed it (pull_onto)")},
        ("session", "branch", "head", "onto")), user_only=True,
        doc="Fast-forward the branch, at exactly that commit, to that upstream commit (nothing of its own is lost). "
            "Refused if any of it changed since. Yours alone, as you confirmed it.")
