"""Claude's own files: trusted folders and past conversations."""
import json
import os
import re
import stat
import time

from . import core


def config_file(home=None):
    """The .claude.json Claude reads: inside its configuration directory when it is told one, else ~/.claude.json, next to
    ~/.claude and not in it (verified, 2.1.357). `home`, here and below: the CLAUDE_CONFIG_DIR Claude runs with, "" for
    none, None for this process's."""
    if home is None:
        home = os.environ.get("CLAUDE_CONFIG_DIR")
    return os.path.join(home, ".claude.json") if home else os.path.expanduser("~/.claude.json")


def _claude_projects(home=None):
    try:
        with open(config_file(home)) as f:
            p = json.load(f).get("projects", {})
        return p if isinstance(p, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _git_root(path):
    p = path
    while True:
        if os.path.exists(os.path.join(p, ".git")):
            return p
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent


def _first_line(path):
    """First line of a regular file, else None. Never opens a FIFO or device: a `.git` the project controls must not
    be able to block the daemon."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        with open(path) as f:
            return f.readline(4096).strip()
    except OSError:
        return None


def _main_repo(path):
    """The main checkout of the repo that the linked worktree `path` really belongs to, else None. A worktree's `.git`
    is a file `gitdir: <main>/.git/worktrees/<name>`, and that admin directory's `gitdir` points back at it: both
    must agree, or a forged `.git` file could borrow a trusted repo's name."""
    line = _first_line(os.path.join(path, ".git"))
    if not line or not line.startswith("gitdir:"):
        return None
    d = os.path.realpath(os.path.join(path, line[7:].strip()))
    wt = os.path.dirname(d)
    if os.path.basename(wt) != "worktrees" or os.path.basename(os.path.dirname(wt)) != ".git" or not os.path.isdir(d):
        return None
    back = _first_line(os.path.join(d, "gitdir"))
    if not back or os.path.realpath(os.path.dirname(os.path.join(d, back))) != os.path.realpath(path):
        return None
    return os.path.dirname(os.path.dirname(wt))


def _linked_worktrees(repo):
    """Existing linked worktrees of the main checkout `repo` (from `.git/worktrees/*/gitdir`)."""
    out = []
    try:
        for e in os.scandir(os.path.join(repo, ".git", "worktrees")):
            back = _first_line(os.path.join(e.path, "gitdir"))
            if back:
                wt = os.path.dirname(os.path.join(e.path, back))  # a relative backlink is against the entry
                if os.path.isdir(wt):
                    out.append(os.path.realpath(wt))
    except OSError:
        pass
    return out


_repo_cache = {}   # cwd -> (when, repo_of result)


def repo_of(cwd, cached=False):
    """Which git repo a folder is in, for grouping sessions: {"root": the main checkout (real path), "wt": True when
    `cwd` is in a linked worktree of it, "name": the worktree's folder name when it is}, or None outside a repo.
    Cached for a few seconds: it is read for every session each time the list is built. cached=True never touches the
    disk (an answer up to any age, or None): for callers holding Store.lock, where a hung mount must not freeze the
    daemon; refresh_repos() fills the cache from outside the lock."""
    now = time.monotonic()
    hit = _repo_cache.get(cwd)
    if cached:
        return hit[1] if hit else None
    if hit and now - hit[0] < 5:
        return hit[1]
    out = None
    if isinstance(cwd, str) and os.path.isabs(cwd):
        g = _git_root(os.path.realpath(cwd))
        if g is not None:
            main = _main_repo(g)
            out = {"root": main or g, "wt": bool(main), "name": os.path.basename(g) if main else None}
    if len(_repo_cache) > 500:
        _repo_cache.clear()
    _repo_cache[cwd] = (now, out)
    return out


def refresh_repos(cwds):
    """Bring repo_of's cache up to date for these folders (reads the disk: never call it under Store.lock)."""
    for c in set(cwds):
        repo_of(c)


def is_linked_worktree(path):
    return _main_repo(os.path.realpath(path)) is not None


def main_of_worktree(path):
    """The main checkout's realpath when `path` is a linked worktree, else None."""
    return _main_repo(os.path.realpath(path))


def _trusted_roots(home=None):
    """The realpaths of the folders the user has accepted Claude's workspace-trust dialog for (each account its own)."""
    return {os.path.realpath(k) for k, v in _claude_projects(home).items()
            if isinstance(v, dict) and v.get("hasTrustDialogAccepted")}


def _trusted(path, explicit):
    """The workspace-trust rule, verified with Claude Code 2.1.325: inside a git repo only the repo root being
    explicitly trusted counts (a trusted parent does not); outside any repo, the folder or any trusted ancestor is
    enough. A genuine linked worktree of a trusted repo counts too (2.1.332). `explicit` is the set from
    _trusted_roots(); `path` must already be a realpath."""
    g = _git_root(path)
    if g is not None:
        # a linked worktree of a trusted repo starts without the dialog too (verified with Claude Code 2.1.332)
        return g in explicit or _main_repo(g) in explicit
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in explicit)


def trust_root(path):
    """What trusting `path` trusts: its git root (a repo is its own trust boundary), else the folder itself."""
    path = os.path.realpath(path)
    return _git_root(path) or path


def folder_trusted(path, home=None):
    """Would Claude start in `path` without stopping at the workspace-trust dialog? (rule: _trusted)"""
    return _trusted(os.path.realpath(path), _trusted_roots(home))


def trust_folder(path, home=None):
    """Record in Claude's .claude.json (config_file: `home` is an account's) that the workspace-trust dialog was accepted for `path` (its git root: a repo is its own
    trust boundary), as accepting it does. Only ever called with the user's explicit say-so (the CLI's --trust or
    its question, New project's trust, New session's for another account). Reads the file whole and replaces it atomically, leaving every other key as it
    was. ponytail: not locked against Claude writing the file at the same moment (a write of its in that instant is
    lost); trust is only ever added, never removed."""
    path = trust_root(path)
    f = os.path.realpath(config_file(home))   # (a symlink to a dotfiles repo stays one)
    try:
        with open(f) as fh:
            data = json.load(fh)
        mode = os.stat(f).st_mode & 0o777
    except FileNotFoundError:
        data, mode = {}, 0o600
    except (OSError, ValueError) as e:
        raise RuntimeError(f"can't read {f} ({e}): not touching it") from None
    if not isinstance(data, dict) or not isinstance(data.get("projects", {}), dict):
        raise RuntimeError(f"{f} isn't what grovy expects: not touching it")
    entry = data.setdefault("projects", {}).get(path)
    if not isinstance(entry, dict):
        entry = data["projects"][path] = {}
    entry["hasTrustDialogAccepted"] = True
    core.atomic_write_json(f, data)
    os.chmod(f, mode)


def trusted_projects(home=None):
    """Folders a phone may start a session in: ones Claude won't stop at the workspace-trust dialog (which would hold
    back every hook), per the _trusted rule. Candidates are Claude's known projects plus git repos directly inside a
    trusted folder."""
    projects = _claude_projects(home)
    explicit = _trusted_roots(home)
    cands = {os.path.realpath(k) for k in projects}
    for r in explicit:
        cands.update(_linked_worktrees(r))
    for r in explicit:
        try:
            for e in os.scandir(r):
                if e.is_dir() and not e.name.startswith(".") and os.path.isdir(os.path.join(e.path, ".git")):
                    cands.add(os.path.realpath(e.path))
        except OSError:
            pass
    tmp = os.path.realpath(os.environ.get("TMPDIR", "/tmp"))
    return sorted(p for p in cands if os.path.isdir(p) and _trusted(p, explicit)
                  and not (p == tmp or p.startswith(tmp + "/")) and p != os.path.expanduser("~"))


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_conv_cache = {}  # transcript path -> ((mtime_ns, size), info)


def claude_home(home=None):
    if home is not None:
        return home or os.path.expanduser("~/.claude")
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


def _project_dir(folder, home=None):
    """Where Claude files `folder`'s transcripts: projects/<path with non-alphanumerics as '-'>."""
    return os.path.join(claude_home(home), "projects", re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(folder)))


def project_mtime(folder, home=None):
    """A rough 'last worked on' time for a trusted folder, for a 'most recent' sort in the pickers: the
    newest Claude transcript started there (a stat each, no parsing), else the folder's own mtime, else 0."""
    import glob
    best = 0.0
    try:
        for p in glob.glob(os.path.join(glob.escape(_project_dir(folder, home)), "*.jsonl")):
            try:
                best = max(best, os.stat(p).st_mtime)
            except OSError:
                pass
    except OSError:
        pass
    if not best:
        try:
            best = os.path.getmtime(folder)
        except OSError:
            pass
    return best


def _text(content, user=False):
    """Plain text of a message: string content, or its text blocks (tool calls/results are skipped)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _conversation(path):
    st = os.stat(path)
    key = (st.st_mtime_ns, st.st_size)
    hit = _conv_cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    info = {"id": os.path.basename(path)[:-6], "cwd": None, "title": None, "first": None, "last": None,
            "messages": 0, "mtime": st.st_mtime}
    custom = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict) or r.get("isSidechain"):
                continue
            t = r.get("type")
            info["cwd"] = info["cwd"] or r.get("cwd")
            if t == "ai-title":
                info["title"] = r.get("aiTitle") or info["title"]
            elif t == "custom-title":
                custom = r.get("customTitle") or custom
            elif t == "user" and not r.get("isMeta"):
                text = _text((r.get("message") or {}).get("content")).strip()
                if text and not text.startswith("<"):  # skip command/caveat/notification wrappers
                    info["messages"] += 1
                    info["first"] = info["first"] or text[:400]
            elif t == "assistant":
                text = _text((r.get("message") or {}).get("content")).strip()
                if text:
                    info["last"] = text[:1200]
    info["title"] = custom or info["title"]
    _conv_cache[path] = (key, info)
    return info


def _belongs(cwd, folder):
    """Claude files a conversation by its project directory, so that's what `claude --resume` from `folder`
    finds. The recorded cwd only disqualifies it when it is a *different* folder that exists here (two folders
    can map to the same directory name). Conversations copied from another machine (cwd /home/<other>/...,
    absent here) and ones that moved into a subfolder or worktree still belong."""
    if not cwd:
        return True
    real = os.path.realpath(cwd)
    if real == folder or real.startswith(folder.rstrip("/") + "/"):
        return True
    return not os.path.exists(cwd)


def conversations(folder, limit=50, home=None):
    """Saved Claude conversations started in `folder`, newest first. Claude stores them under
    projects/<folder with non-alphanumerics as '-'>/<id>.jsonl; each one's own cwd is verified too."""
    import glob
    folder = os.path.realpath(folder)
    d = _project_dir(folder, home)
    out = []
    for p in glob.glob(os.path.join(glob.escape(d), "*.jsonl")):
        if not UUID_RE.match(os.path.basename(p)[:-6]):
            continue
        try:
            c = _conversation(p)
        except OSError:
            continue
        if c["messages"] and _belongs(c["cwd"], folder):
            out.append(c)
    return sorted(out, key=lambda c: -c["mtime"])[:limit]


def live_conversations(home=None):
    """{conversation id: pid} of running claude processes. Best effort: reads Claude Code's own
    (undocumented) ~/.claude/sessions/<pid>.json and requires the pid to be alive with the same start time."""
    import glob
    out = {}
    for f in glob.glob(os.path.join(glob.escape(claude_home(home)), "sessions", "*.json")):
        try:
            with open(f) as fh:
                d = json.load(fh)
            with open(f"/proc/{int(d['pid'])}/stat") as fh:
                stat = fh.read()
            if stat[stat.rindex(")") + 2:].split()[19] == str(d.get("procStart")):
                out[d["sessionId"]] = int(d["pid"])
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            continue
    return out


def copy_conversation(folder, sid, source, destination):
    """Copy a conversation of `folder` from one Claude home to another under a new id, keeping its cwd and message ids.
    Lines that don't parse (half-written ones: the conversation may be open) are left out. Returns the copy's Path; its
    stem is the new id."""
    import uuid
    from pathlib import Path
    if not UUID_RE.fullmatch(sid):
        raise ValueError("invalid conversation id")
    src = Path(_project_dir(folder, source)) / (sid + ".jsonl")
    new_id = str(uuid.uuid4())
    dst = Path(_project_dir(folder, destination)) / (new_id + ".jsonl")
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with src.open(encoding="utf-8", errors="replace") as reader, dst.open("x", encoding="utf-8") as writer:
        try:
            os.fchmod(writer.fileno(), 0o600)
            for line in reader:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                for k in ("sessionId", "session_id"):   # (Claude writes both)
                    if row.get(k):
                        row[k] = new_id
                writer.write(json.dumps(row) + "\n")
            writer.flush()
        except Exception:
            dst.unlink(missing_ok=True)
            raise
    return dst
