"""Issues: a session for one small fix, in a git worktree of its own, merged back and cleaned up in one tap.

⋯ → New issue (extensions/issues.js) starts one: a branch off the repo's default branch, checked out in
`<repo>/.claude/worktrees/<name>` (inside the trusted repo, so Claude starts there without its trust dialog: verified
with Claude Code 2.1.327), and a session there whose first message is what you wrote. ⋯ → Finish issue merges it:
fast-forward only, done by grovy, never by Claude. Then the session, the worktree and the branch go. If the default
branch moved on in the meantime, grovy rebases the branch onto it (one tap, no Claude); only a rebase that hits a
conflict falls back to asking Claude. See docs/DESIGN.md, "Issues".

Imported by the hook (for the SessionStart note), so it stays import-cheap.
"""
import os
import re
import subprocess

from . import core, projects, sessions, states

GIT_TIMEOUT = 60
MAX_TEXT = 4000
LIST_MAX = 20   # commits / changed files listed in a status


class GitError(RuntimeError):
    pass


def git(cwd, *args, timeout=GIT_TIMEOUT):
    """git in `cwd` (argument array, no prompt for credentials); stdout, or GitError with git's own message."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=timeout, env=env,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} took more than {timeout}s") from None
    except OSError as e:
        raise GitError(f"can't run git: {e}") from None
    if r.returncode:
        raise GitError((r.stderr or r.stdout).strip()[-600:] or f"git {args[0]} failed")
    return r.stdout


def path():
    return os.path.join(core.state_dir(), "issues.json")


def repo_root(folder):
    """`folder` if it is the top of a git repository's main checkout (not a linked worktree), else None."""
    try:
        top = git(folder, "rev-parse", "--show-toplevel").strip()
        own, common = (git(folder, "rev-parse", "--path-format=absolute", x).strip()
                       for x in ("--git-dir", "--git-common-dir"))
    except GitError:
        return None
    return folder if os.path.realpath(top) == os.path.realpath(folder) and own == common else None


def default_branch(root):
    """The repository's default branch, as a local branch: origin's HEAD if it has one, else main or master."""
    names = []
    try:
        names.append(git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip().split("/", 1)[1])
    except (GitError, IndexError):
        pass
    for b in names + ["main", "master"]:
        try:
            git(root, "show-ref", "--verify", "--quiet", "refs/heads/" + b)
            return b
        except GitError:
            continue
    raise GitError("no default branch: this repository has no main or master branch")


def worktrees_dir(root):
    return os.path.join(root, ".claude", "worktrees")


def grovy_repo():
    """The main checkout of grovy's own source tree (core.HERE), or None. core.HERE may be a linked worktree (grovy
    running from one): resolve to the main checkout, which is where issues are filed. Returns None unless that root is
    a git repository whose top is grovy itself (has grovy.py and grovylib/) — so grovy's source dropped *inside* a
    larger repo (a monorepo) resolves to that enclosing repo and is refused, rather than filing against the wrong one."""
    here = core.HERE
    try:
        common = git(here, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    except GitError:
        return None
    root = repo_root(os.path.dirname(common) if os.path.basename(common) == ".git" else here)
    if not root or not (os.path.isfile(os.path.join(root, "grovy.py"))
                        and os.path.isdir(os.path.join(root, "grovylib"))):
        return None
    return root


def slug(text):
    words = re.findall(r"[a-z0-9]+", text.lower())
    out = ""
    for w in words:
        if len(out) + len(w) + 1 > 20:
            break
        out = f"{out}-{w}" if out else w
    return out or (words[0][:20] if words else "fix")


def _exclude(root):
    """Keep the worktrees out of `git status` in the main checkout (locally, never in a committed .gitignore)."""
    info = os.path.join(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip(), "info")
    line = "/.claude/worktrees/"
    f = os.path.join(info, "exclude")
    try:
        with open(f) as fh:
            if line in fh.read().split("\n"):
                return
    except FileNotFoundError:
        pass
    os.makedirs(info, exist_ok=True)
    with open(f, "a") as fh:
        fh.write("\n" + line + "\n")


def add_worktree(root, name, base, harden=False):
    """harden: the commit may be someone else's (a PR): no filter the user configured (git-lfs's smudge, which would
    fetch from a server the commit's .lfsconfig names, or any other) runs on its files at checkout, and no hook."""
    wt = os.path.join(worktrees_dir(root), name)
    if os.path.lexists(wt):
        raise GitError(f"{wt} already exists")
    _exclude(root)
    opts = []
    if harden:
        try:
            names = git(root, "config", "--name-only", "--get-regexp", r"^filter\.")
        except GitError:   # exit 1: no filter configured
            names = ""
        # filter.<driver>.<key>: the driver's own name may hold dots (filter.my.drv.smudge is driver "my.drv")
        drivers = {n[len("filter."):n.rfind(".")] for n in names.split("\n") if n.startswith("filter.") and n.count(".") >= 2}
        for d in sorted(drivers):
            opts += ["-c", f"filter.{d}.smudge=cat", "-c", f"filter.{d}.process=", "-c", f"filter.{d}.required=false"]
        opts += ["-c", "core.hooksPath=/dev/null"]
    git(root, *opts, "worktree", "add", "-b", name, wt, base)
    return wt


def remove_worktree(issue, force=False):
    root, branch = issue["root"], issue["branch"]
    git(root, "worktree", "remove", *(["--force"] if force else []), issue["worktree"])
    if not force:
        # Merged into the base branch, not into whatever the main checkout has out (`git branch -d` checks that one,
        # so it refused whenever the checkout was on another branch).
        try:
            git(root, "merge-base", "--is-ancestor", f"refs/heads/{branch}", f"refs/heads/{issue['base']}")
        except GitError:
            raise GitError(f"{branch} isn't in {issue['base']}: kept") from None
    git(root, "branch", "-D", branch)


def status(issue):
    """Where the issue's branch stands against its base: commits on it, whether the base moved on, uncommitted
    changes in its worktree."""
    root, base, branch, wt = issue["root"], issue["base"], issue["branch"], issue["worktree"]
    rng = f"{base}..{branch}"
    log = git(root, "log", "--format=%h %s", f"--max-count={LIST_MAX}", rng, "--")
    out = {"branch": branch, "base": base, "root": root,
           "ahead": int(git(root, "rev-list", "--count", rng, "--")),
           "behind": int(git(root, "rev-list", "--count", f"{branch}..{base}", "--")),
           "commits": [line for line in log.split("\n") if line],
           "tip": git(root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").strip()}
    try:
        changes = git(wt, "status", "--porcelain", "--untracked-files=normal")
        out["dirty"] = [line for line in changes.split("\n") if line][:LIST_MAX]
    except GitError as e:
        out["dirty"], out["error"] = [], str(e)
    return out


def fast_forward(issue, tip):
    """Move the base branch to the issue's branch, fast-forward only. Where the base is checked out, by a merge
    there (git refuses if your own uncommitted changes there are in the way, and changes nothing); otherwise by
    moving the ref, only from the commit it was checked against."""
    root, base, branch = issue["root"], issue["base"], issue["branch"]
    old = git(root, "rev-parse", "--verify", f"refs/heads/{base}^{{commit}}").strip()
    new = git(root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").strip()
    if new != tip:   # Claude committed again after the user looked: they must see that first
        raise GitError(f"{branch} has new commits since you looked: open Finish issue again")
    try:
        git(root, "merge-base", "--is-ancestor", old, new)
    except GitError:
        raise GitError(f"{base} has moved on since this issue started: rebase onto it first") from None
    where = None
    cur = None
    for line in git(root, "worktree", "list", "--porcelain").split("\n"):
        if line.startswith("worktree "):
            cur = line[9:]
        elif line == f"branch refs/heads/{base}":
            where = cur
    if where:
        git(where, "merge", "--ff-only", "--no-edit", new)
    else:
        git(root, "update-ref", "-m", f"grovy: finish issue {branch}", f"refs/heads/{base}", new, old)
    return old, new


def rebase(issue):
    """Rebase the issue's branch onto its base, in the branch's own worktree. Returns the branch's new tip. On a
    conflict the rebase is aborted — restoring the worktree to where it was — and GitError is raised, so the caller
    can fall back to asking Claude. A rebase that never starts (e.g. the base ref is gone) also raises, leaving the
    worktree untouched; its message says so rather than blaming a conflict."""
    base, wt = issue["base"], issue["worktree"]
    try:
        git(wt, "rebase", f"refs/heads/{base}")
    except GitError as e:
        try:
            git(wt, "rebase", "--abort")   # succeeds iff a rebase was in progress: a real conflict, now undone
        except GitError:
            why = (str(e).splitlines() or [""])[0][:120].strip() or "the rebase wouldn't start"
            raise GitError(f"couldn't rebase onto {base} ({why}): ask Claude to rebase") from None
        raise GitError(f"the rebase onto {base} hit conflicts grovy can't resolve on its own: ask Claude "
                       f"to rebase") from None
    return git(wt, "rev-parse", "--verify", "HEAD^{commit}").strip()


def context_for(name):
    """What Claude is told at SessionStart in an issue's session (the hook calls this; never raises)."""
    try:
        issue = (core.read_json(path(), {}) or {}).get(name)
        if not isinstance(issue, dict):
            return ""
        if isinstance(issue.get("note"), str):   # a plugin's issue (a PR review) says what it is itself
            return issue["note"]
        return (f"grovy: this session is an issue: one small change, in its own git worktree on branch "
                f"`{issue['branch']}`, made from `{issue['base']}`. Make the change here, run the project's tests, "
                f"and commit it on this branch (leave nothing uncommitted). Don't merge, push or switch branches: "
                f"the user reviews the commits and merges them from grovy (fast-forward only). If asked to rebase, "
                f"rebase onto `{issue['base']}`.")
    except Exception:   # the hook must never fail on this
        return ""


class Issues:
    """Start, inspect, finish and discard issues: part of Store. Git runs outside self.lock (it can take seconds);
    self.issue_lock keeps two issue actions from interleaving."""

    def _save_issues(self):   # under self.lock
        core.atomic_write_json(self.issues_path, self.issues)

    def _issue(self, name):
        with self.lock:
            name = self._canon(name)
            issue = self.issues.get(name)
            return name, (dict(issue) if issue else None)

    def issue_projects(self):
        """Trusted folders that are git repositories, each with the branch an issue would start from."""
        out = []
        for p in self.lifecycle.trusted_projects():
            if repo_root(p):
                try:
                    out.append({"path": p, "base": default_branch(p), "recent": projects.project_mtime(p)})
                except GitError:
                    pass
        return 200, out

    def create_issue(self, folder, text, ask=False, start=None, stem=None, note=None, tag=None, extra=None, kind="sdk"):
        """start: a commit to branch from (default: the tip of the default branch); stem: the session/branch name to
        start from (default: from the text); note: what Claude is told at SessionStart instead of the issue note; tag:
        the plugin that owns it (grovy.start_issue): such an issue isn't merged with Finish issue, its plugin ends it.
        extra: more arguments for claude (after grovy's own). kind: "sdk" (default) or "tui", as for a new session. A start commit is checked out with filters and hooks off."""
        if kind not in ("tui", "sdk"):
            return 400, "kind must be tui or sdk"
        if extra is not None and not (isinstance(extra, list) and all(isinstance(a, str) for a in extra)):
            return 400, "extra: a list of claude arguments"
        if start is not None and not (isinstance(start, str) and re.fullmatch(r"[0-9a-f]{40}", start)):
            return 400, "start must be a full commit hash"
        if stem is not None and not (isinstance(stem, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,28}", stem)):
            return 400, "name: lowercase letters, digits and -, up to 29 (room for a -99 after it)"
        if note is not None and not (isinstance(note, str) and len(note) <= MAX_TEXT):
            return 400, f"note: text of at most {MAX_TEXT} characters"
        if not isinstance(text, str) or not text.strip():
            return 400, "say what the issue is"
        if text.lstrip()[:1] in ("/", "!"):
            return 400, "start with words: a leading / or ! would be taken as a command"
        if len(text) > MAX_TEXT:
            return 413, f"keep it under {MAX_TEXT} characters: an issue is one small change"
        if not isinstance(folder, str) or folder not in self.lifecycle.trusted_projects() or not repo_root(folder):
            return 400, "pick one of the listed projects"
        with self.issue_lock:
            try:
                base = default_branch(folder)
                reg = sessions.registry()
                branches = set(git(folder, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split())
                stem = stem or "issue-" + slug(text)
                if start:
                    git(folder, "cat-file", "-e", f"{start}^{{commit}}")
                name = next(n for n in [stem] + [f"{stem}-{i}" for i in range(2, 100)]
                            if not sessions.name_in_use(reg, n) and n not in self.sessions and n not in branches
                            and not os.path.lexists(os.path.join(worktrees_dir(folder), n)))
                wt = add_worktree(folder, name, start or base, harden=bool(start))
            except StopIteration:
                return 409, "too many issues with this name: finish some first"
            except GitError as e:
                return 409, str(e)
            issue = {"root": folder, "base": base, "branch": name, "worktree": wt, "created": core.now()}
            issue.update({k: v for k, v in (("note", note), ("tag", tag), ("start", start)) if v is not None})
            with self.lock:
                self.issues[name] = issue
                self._save_issues()   # before the session starts: its SessionStart hook reads this
            try:
                self.lifecycle.start(name, wt, (["--permission-mode", "default"] if ask is True else []) + (extra or []),
                                     kind=kind)
            except (ValueError, RuntimeError) as e:
                with self.lock:
                    self.issues.pop(name, None)
                    self._save_issues()
                try:
                    remove_worktree(issue, force=True)
                except GitError:
                    pass
                return 409, str(e)
        self.reconcile()
        code, p = self.enqueue(name, text.strip())   # typed once Claude is ready (a hook-confirmed idle state)
        return 200, {"name": name, "queued": code == 200}

    def issue_status(self, name):
        name, issue = self._issue(name)
        if not issue:
            return 404, "not an issue"
        try:
            st = status(issue)
        except GitError as e:
            return 409, str(e)
        with self.lock:
            s = self.sessions.get(name) or {}
            st["state"] = s.get("state")
        return 200, st

    def _busy(self, name):
        with self.lock:
            s = self.sessions.get(name)
            if not s or s["state"] == "exited":
                return None
            if s["state"] not in states.INPUT_STATES or self._pending(name):
                return "Claude is still working on it: wait until it's done"
        return None

    def _others_in(self, name, worktree):
        """Other live sessions working in the issue's worktree, now (`cwd`) or from their start (`start_cwd`)."""
        with self.lock:
            cand = [(n, s.get("cwd"), s.get("start_cwd")) for n, s in self.sessions.items()
                    if n != name and s.get("state") != "exited"]
        live, wt = self.tmux_live(), os.path.realpath(worktree)   # paths resolved outside the lock
        return sorted(n for n, *cwds in cand if n in live and any(
            c and (os.path.realpath(c) == wt or os.path.realpath(c).startswith(wt + "/")) for c in cwds))

    def _close(self, name, issue, force):
        """After the merge (or to discard): stop the session, remove its worktree and branch, forget it."""
        notes = []
        if name in self.tmux_live():
            try:
                self.lifecycle.kill(name)
            except (ValueError, RuntimeError) as e:
                notes.append(f"couldn't stop the session: {e}")
        self.reconcile()
        others = self._others_in(name, issue["worktree"])
        if others:   # another session (started from ＋ in the issue's worktree) works there: never pull it away
            notes.append(f"the worktree and branch stay: {', '.join(others)} {'is' if len(others) == 1 else 'are'} "
                         "working in it")
        else:
            try:
                remove_worktree(issue, force=force)
            except GitError as e:
                notes.append(f"the worktree or branch is still there ({e})")
        with self.lock:
            self.issues.pop(name, None)
            self._save_issues()
        if name not in self.tmux_live():
            self.forget(name)
        return notes

    def finish_issue(self, name, tip=None):
        """Fast-forward the base branch to the issue's commits, then close the issue. Refused, changing nothing,
        while Claude works, with uncommitted changes, with no commits, or when the base moved on."""
        with self.issue_lock:
            name, issue = self._issue(name)
            if not issue:
                return 404, "not an issue"
            if issue.get("tag"):
                return 409, f"this session belongs to the {issue['tag']} plugin: it isn't merged from here"
            if not isinstance(tip, str) or not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", tip):
                return 400, "tip: the commit you reviewed (from the issue's status)"
            why = self._busy(name)
            if why:
                return 409, why
            try:
                st = status(issue)
                if st.get("error"):
                    return 409, st["error"]
                if st["dirty"]:
                    return 409, "there are uncommitted changes in the issue's worktree: ask Claude to commit them"
                if not st["ahead"]:
                    return 409, "nothing to merge: there are no commits on the issue's branch"
                old, new = fast_forward(issue, tip)
            except GitError as e:
                return 409, str(e)
            notes = self._close(name, issue, force=False)
        msg = f"{issue['base']} moved to {new[:7]} ({st['ahead']} commit{'s' if st['ahead'] > 1 else ''})"
        return 200, {"message": msg + ("; " + "; ".join(notes) if notes else ""), "base": issue["base"],
                     "from": old, "to": new}

    def rebase_issue(self, name):
        """Rebase the issue's branch onto its base, done by grovy (no Claude) when it's automatic. Refused, changing
        nothing, while Claude is working, with uncommitted changes in the worktree, or when the base hasn't moved. A
        rebase that hits a conflict is aborted (worktree unchanged) and 409s with a message to ask Claude."""
        with self.issue_lock:
            name, issue = self._issue(name)
            if not issue:
                return 404, "not an issue"
            if issue.get("tag"):
                return 409, f"this session belongs to the {issue['tag']} plugin: it isn't rebased from here"
            why = self._busy(name)
            if why:
                return 409, why
            try:
                st = status(issue)
                if st.get("error"):
                    return 409, st["error"]
                if st["dirty"]:
                    return 409, "there are uncommitted changes in the issue's worktree: ask Claude to commit them"
                if not st["behind"]:
                    return 409, f"{issue['base']} hasn't moved on: there's nothing to rebase"
                new = rebase(issue)
            except GitError as e:
                return 409, str(e)
        return 200, {"message": f"rebased onto {issue['base']}", "tip": new}

    def discard_issue(self, name, tag=None, idle_only=False):
        """Drop the issue: its session, worktree and branch, commits and uncommitted changes included. tag: only if
        that plugin owns it (grovy.close_issue); idle_only: refused while Claude is mid-turn or waiting on the user."""
        with self.issue_lock:
            name, issue = self._issue(name)
            if not issue or (tag is not None and issue.get("tag") != tag):
                return 404, "not an issue"
            why = self._busy(name) if idle_only else None
            if why:
                return 409, why
            notes = self._close(name, issue, force=True)
        return 200, {"message": "discarded" + ("; " + "; ".join(notes) if notes else "")}

    def report_grovy_issue(self, note, context="", ask=False, routed=False):
        """File an issue in grovy's own repository from the phone's "report" overlay (extensions/report.js): the user
        painted over the screen and wrote what's wrong. Composes the agent's first message (their note, then the
        captured on-screen context, with grovy's repo and commit) and creates the issue exactly like create_issue.
        On a graft, from its own page, it is refused with a clear message rather than quietly filed on the graft's own
        copy (which isn't the one that gets merged and deployed); routed=True (the trunk's page sent it here, the user
        having picked this machine to run it on) skips that refusal: the copy is the one they chose."""
        from . import remote   # lazy: this module is imported by the hook, so keep its import cheap
        if not isinstance(note, str) or not note.strip():
            return 400, "say what you don't like"
        trunk = None if routed else remote.trunk_host()
        if trunk:
            return 409, (f"this grovy is grafted onto {trunk}: open the report from the trunk's page and pick this "
                         "machine to run it on (or file it on the trunk itself)")
        root = grovy_repo()
        if not root:
            return 409, "can't find grovy's own git repository to file the issue against"
        if root not in self.lifecycle.trusted_projects():
            return 409, (f"trust the grovy repo first: run `claude` in {root} once and accept its trust prompt, "
                         "then try again")
        try:
            commit = git(root, "rev-parse", "--short", "HEAD").strip()
        except GitError:
            commit = "?"
        body = context.strip() if isinstance(context, str) else ""
        # The phone splits the message on this exact header line to render it (reportParts/REPORT_HEAD in index.html):
        # show the note and screenshot, hide the context. Keep the two in step if you reword it.
        header = ("Filed from the grovy phone UI: I painted over part of the screen to point at what I mean.\n"
                  f"grovy: {root} @ {commit}")
        text = note.strip() + "\n\n---\n" + header + (("\n\n" + body) if body else "")
        if len(text) > MAX_TEXT:   # the captured context mustn't push it past the issue-text limit
            text = text[:MAX_TEXT - 1].rstrip() + "…"
        return self.create_issue(root, text, ask)
