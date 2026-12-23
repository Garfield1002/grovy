"""Start, resume, rename, restart, stop and forget sessions; reconcile with tmux."""
import os
import sys

from . import accounts, claude, commands, core, newproject, projects, sessions, states, tmuxctl


OOM_TRIES = 3         # reconcile passes that try to shield one session's Claude from the OOM killer before giving up
CONFIRM_TIMEOUT = 30    # seconds for UserPromptSubmit to confirm an injected prompt


class Lifecycle:
    """tmux/claude side effects for phone-initiated lifecycle actions (swappable in tests)."""

    @staticmethod
    def trusted_projects(home=None):
        return projects.trusted_projects(*([home] if home else []))

    @staticmethod
    def start(name, path, extra, kind="tui", profile=None):
        sessions.start_session(name, path, extra, kind, profile=profile)
        sessions.check_started(name, path, extra, kind=kind)

    @staticmethod
    def trust_folder(path, home=None):
        projects.trust_folder(path, home)

    @staticmethod
    def accept_trust(name, path):
        newproject.accept_trust(name, path)

    @staticmethod
    def resume(name, trust=None):
        return sessions.resume_session(name, trust=trust)

    @staticmethod
    def conversations(path):
        return projects.conversations(path)

    @staticmethod
    def live_conversations():
        return projects.live_conversations()

    @staticmethod
    def kill(name):
        sessions.kill_session(name)

    @staticmethod
    def rename(old, new):
        sessions.rename_session(old, new)


class SessionLifecycle:
    """Start, resume, rename, restart, stop and forget sessions; reconcile with tmux: part of Store."""

    # ------------------------------------------------------------ lifecycle (phone)
    def _trusted_by(self, profile):
        """The folders this Claude account (None: the default) trusts. Each account has its own list. ValueError."""
        return self.lifecycle.trusted_projects(*([accounts.directory(profile)] if profile is not None else []))

    def folders(self, profile=None):
        """What New session offers: (200, folders, the account's Claude home or None), or (400, why, None). For an
        account also the default one's folders: `create` asks before starting in one it doesn't trust itself."""
        try:
            got = set(self._trusted_by(None)) | (set(self._trusted_by(profile)) if profile is not None else set())
            return 200, sorted(got), accounts.directory(profile) if profile is not None else None
        except ValueError as e:
            return 400, str(e), None

    def all_folders(self):
        """The folders any of the user's Claude accounts trusts."""
        got = set(self._trusted_by(None))
        for name in accounts.profiles():
            try:
                got.update(self._trusted_by(name))
            except ValueError:   # gone just now
                pass
        return sorted(got)

    def conversations(self, path, profile=None):
        """Past conversations in a listed folder, each marked with where it's currently open, if anywhere."""
        code, listed, home = self.folders(profile)
        if code != 200:
            return code, listed
        if not isinstance(path, str) or path not in listed:
            return 400, "pick one of the listed folders"
        convs = projects.conversations(path, home=home) if profile else self.lifecycle.conversations(path)
        live_ccs = self._live_ccs_conversations(home)
        live_any = projects.live_conversations(home) if profile else self.lifecycle.live_conversations()
        for c in convs:
            c["open_in"] = ("grovy:" + live_ccs[c["id"]]) if c["id"] in live_ccs else \
                ("terminal" if c["id"] in live_any else None)
        return 200, convs

    def _live_ccs_conversations(self, home=None):
        """{conversation id: session} of the running sessions whose Claude files its conversations in this home's folder
        (two folders may hold the same id, one copied by hand; an account may also be the default one's folder)."""
        def filed(h):
            return os.path.realpath(projects.claude_home(h))
        here = filed(home)
        live = self.tmux_live()
        with self.lock:
            return {s["claude_session_id"]: n for n, s in self.sessions.items()
                    if n in live and s.get("claude_session_id") and s.get("state") != "exited"
                    and filed(s.get("home")) == here}

    def create(self, name, path, ask, resume=None, fork=False, model=None, kind="sdk", profile=None, copy_to=None,
               trust=None):
        """New session from the phone: only in a folder Claude already trusts (no blocking trust dialog).
        With resume=<conversation id>, continue (or, with fork, copy) a past conversation from that folder.
        profile: the Claude account (None: the default). With copy_to, start an independent copy of the conversation in
        that account (empty string: the default). Trust is per account: in a folder the account doesn't trust, nothing
        starts (428, a sessions.Untrusted) unless trust is that answer's `folder`: the user's yes to what the question
        named, for this account, which is recorded.
        With model, the session keeps that model (`--model`, remembered for resume/Update) over ⚙ → Model's.
        kind "sdk" (the default; every way of starting a session gives it unless told "tui"): claude runs headless under grovy's
        runner (sdkrun.py) instead of its terminal UI. Either way the folder must already be trusted: that is the consent
        (an SDK session would run the folder's hooks and MCP servers without any dialog, so it is never started elsewhere)."""
        if kind not in ("tui", "sdk"):
            return 400, "kind must be tui or sdk"
        if not core.valid_name(name):
            return 400, "name: letters, digits, - and _ (max 32)"
        code, listed, _ = self.folders(profile)
        if code != 200:
            return code, listed
        if not isinstance(path, str) or path not in listed:
            return 400, "pick one of the listed folders"
        if sessions.name_in_use(sessions.registry(), name):
            return 409, f"the name {name} is taken (by a session or a renamed session's old name)"
        extra = ["--permission-mode", "default"] if ask is True else []
        if model not in (None, ""):
            if not isinstance(model, str) or not claude.MODEL_RE.fullmatch(model):
                return 400, "not a model name"
            extra += ["--model", model]
        if copy_to is not None and (resume is None or copy_to == (profile or "")):
            return 400, "choose another Claude account for the copy"
        target = profile if copy_to is None else None if copy_to == "" else copy_to   # the account it will run as
        try:
            # (the list holds the folders the account knows of; one it never opened may be trusted through its parent)
            refused = None if path in self._trusted_by(target) else sessions.untrusted(
                path, accounts.directory(target) if target else None, sessions.who(target))
        except ValueError as e:
            return 400, str(e)
        if resume is not None:
            code, convs = self.conversations(path, profile)
            if code != 200:
                return code, convs
            conv = next((c for c in convs if c["id"] == resume), None)
            if not conv:
                return 400, "unknown conversation for this folder"
            opened = conv["open_in"]
            if copy_to is not None:
                fork = False
            elif opened and opened.startswith("grovy:"):
                return 409, f"already open in session {opened[6:]}"
            elif opened and fork is not True:
                return 409, "this conversation is open in another terminal: fork a copy instead"
        if refused and trust != refused.folder:
            return 428, refused
        if refused:   # before claude starts: it rewrites this file at start-up. A failed start leaves it trusted.
            try:
                self.lifecycle.trust_folder(path, *([accounts.directory(target)] if target else []))
            except (OSError, ValueError, RuntimeError) as e:
                return 409, f"couldn't trust the folder: {e}"
        copy = None
        if copy_to is not None:
            try:
                copy = projects.copy_conversation(path, resume, accounts.directory(profile), accounts.directory(target))
            except (OSError, ValueError) as e:
                return 409, f"couldn't copy the conversation: {e}"
            resume = copy.stem
        if resume is not None:
            extra += ["--resume", resume] + (["--fork-session"] if fork is True else [])
        try:
            self.lifecycle.start(name, path, extra, kind=kind, **({"profile": target} if target else {}))
        except (ValueError, RuntimeError) as e:
            # claude can die after the registry entry was written ("exited immediately"): the name was free above, so
            # whatever is held under it is this failed start, and it must not stay in the list, blocking the name.
            # (forget refuses a session that is still running, so a session of someone else's is never touched.)
            self.forget(name)
            self._drop_copy(copy, name)
            return 409, str(e)
        self.reconcile()
        return 200, "started"

    def _drop_copy(self, copy, name):
        """No session came of a conversation's copy: leave no stray one behind (but never one a session still uses)."""
        try:
            # (asked by name too: a session that couldn't be tagged isn't in tmux_live(), but runs)
            if copy is not None and name not in self.tmux_live() and tmuxctl.tmux(
                    "has-session", "-t", "=" + tmuxctl.tmux_name(name), check=False).returncode != 0:
                copy.unlink(missing_ok=True)
        except (OSError, RuntimeError) as e:
            print(f"grovyd: a conversation's copy was left behind: {e}", file=sys.stderr)

    def resume(self, name, trust=None):
        """trust: as in `create`."""
        try:
            msg = self.lifecycle.resume(name, **({"trust": trust} if trust is not None else {}))
        except (ValueError, RuntimeError) as e:
            if e.args and isinstance(e.args[0], sessions.Untrusted):
                return 428, e.args[0]
            return 409, str(e)
        self.reconcile()
        return 200, msg

    def rename(self, old, new):
        """Rename a session (live or ended) and move everything the daemon holds for it."""
        if not isinstance(new, str) or not core.valid_name(new):
            return 400, "name: letters, digits, - and _ (max 32)"
        with self.lock:  # held across the tmux rename so no reconcile sees a half-renamed session
            old = self._canon(old)
            if old not in self.sessions:
                return 404, "unknown session"
            if new in self.sessions and new != old:
                return 409, f"the name {new} is already taken"
            if (self.issues.get(old) or {}).get("tag") and new != old:   # its plugin knows it by this name
                return 409, f"{old} belongs to the {self.issues[old]['tag']} plugin: it keeps its name"
            try:
                self.lifecycle.rename(old, new)
            except (ValueError, RuntimeError) as e:
                return 409, str(e)
            if new != old:
                s = self.sessions.pop(old)
                s["name"] = new
                self.sessions[new] = s
                if old in self.events:
                    q = self.events.pop(old)
                    for r in q:
                        r["session"] = new
                    self.events[new] = q
                if old in self.live:
                    self.live[new] = self.live.pop(old)
                if old in self._full:
                    self._full[new] = self._full.pop(old)
                for p in self.prompts + self.sidequeries + list(self.perms.values()) + list(self.pages.values()):
                    if p["session"] == old:
                        p["session"] = new
                self._save_pages()
                if old in self.issues:
                    self.issues[new] = self.issues.pop(old)
                    self._save_issues()
                self.aliases = {a: (new if n == old else n) for a, n in self.aliases.items()}
                self.aliases[old] = new
                self.aliases.pop(new, None)
                self._record(new, "Renamed", {"from": old, "to": new})
                self._save_state()
                self._save_prompts()
        self.publish(old)
        self.publish(new)
        return 200, new

    def restart(self, name, force=False, trust=None):
        """"Update": stop + resume in one step, so the session picks up new grovy settings (hooks, status line).
        Without force, only when nothing can be cut off: Claude idle, no background tasks, no pending request,
        no prompt in flight. force=True is the user's explicit, one-time "update anyway": what was running is
        cut off (the conversation itself is resumed). trust: as in `create` (428 when it must be asked)."""
        entry = sessions.registry().get(name)
        try:   # a resume that would be refused: don't stop it
            refused = sessions.resume_refused(entry) if entry else None
        except ValueError as e:
            refused = str(e)
        with self.lock:
            s = self.sessions.get(name)
            if not s:
                return 404, "unknown session"
            if s["state"] == "exited":
                return 409, "the session has ended: use Resume"
            if isinstance(refused, sessions.Untrusted):
                if trust != refused.folder:
                    return 428, refused
            elif refused:
                return 409, f"{refused}: it couldn't start again, so it was left running"
            busy = [why for why, cond in (
                (f"Claude is {states.LABELS.get(s['state'], s['state'])}", s["state"] not in ("idle", "error")),
                (f"{s.get('background')} background task(s) are running", s.get("background")),
                ("a request is waiting for your answer", self._pending(name)),
                ("a message is being sent", any(p["session"] == name and p["status"] in ("queued", "injected")
                                                for p in self.prompts))) if cond]
            if busy and not force:
                return 409, "not now: " + "; ".join(busy)
            if busy:
                self._record(name, "Updated", {"forced": True, "cut_off": busy})
        try:
            self.lifecycle.kill(name)
        except (ValueError, RuntimeError) as e:
            return 409, str(e)
        self.reconcile()
        code, msg = self.resume(name, trust)
        return (200, "updated: " + msg) if code == 200 else (code, "stopped, but resume failed: " + msg)

    def stop_if_quiet(self, name, quiet, why):
        """Stop a session only if, right now, nothing can be cut off (idle or error, no background work, no pending
        request, no prompt in flight) and nothing happened for `quiet` seconds. Re-checked under the lock, so a session
        that just got busy is left alone (but not one that turns busy during the tmux kill that follows). Records `why`
        as an "Idle stop" event once stopped. Returns (status, message)."""
        with self.lock:
            s = self.sessions.get(name)
            if not s:
                return 404, "unknown session"
            if (s["state"] not in states.INPUT_STATES or s.get("background") or self._pending(name)
                    or any(p["session"] == name and p["status"] in ("queued", "injected") for p in self.prompts)
                    or not s["last_event"] or core.now() - s["last_event"] < quiet):
                return 409, "not idle"
        code, msg = self.kill(name)
        if code == 200:   # recorded only once it is stopped (the record works on an ended session too)
            with self.lock:
                self._record(name, "Idle stop", {"why": why})
        return code, msg

    def forget(self, name, stop=False):
        """Remove an ended session from the list (its conversation stays resumable from ＋). With `stop`, a running
        one is stopped first (after the issue check, so a refused session is left running)."""
        running = name in self.tmux_live()
        if running and not stop:
            return 409, f"{name} is still running; stop it first"
        if name in self.issues:   # its worktree and branch would be left with no way to finish or discard them
            if self.issues[name].get("tag"):
                return 409, f"{name} belongs to the {self.issues[name]['tag']} plugin: close it from there"
            return 409, f"{name} is an issue: open it and use ⋯ → Finish issue (or Discard) instead"
        if running:
            code, msg = self.kill(name)
            if code != 200:
                return code, msg
            if name in self.tmux_live():
                return 409, f"{name} is still running; stop it first"
        with sessions.registry_locked() as reg:
            entry = reg.pop(name, None)
            if entry is None and name not in self.sessions:
                return 404, "unknown session"
        with self.lock:
            self.sessions.pop(name, None)
            self.live.pop(name, None)
            self._tombstone(name, (entry or {}).get("aliases") or ())
            self._save_state()
            for pid in [k for k, p in self.pages.items() if p["session"] == name]:
                self._drop_page(pid)
        self.publish(name)
        return 200, "removed"

    def kill(self, name):
        try:
            self.lifecycle.kill(name)
        except (ValueError, RuntimeError) as e:
            return 409, str(e)
        self.reconcile()
        return 200, "stopped"

    # ------------------------------------------------------------ reconciliation
    def _tombstone(self, name, aliases=()):
        """Under the lock, as a session is dropped: a later session of this name, or of a name it was renamed from,
        must not inherit its history. `Forgot` lists the names the session's records were logged under; `_load` and
        `history()` drop the records before it that were logged under one of them, and only those (a session renamed
        *to* one of these names later keeps its own, logged under its own name)."""
        names = {name, *aliases, *(a for a, n in self.aliases.items() if n == name)}
        self._record(name, "Forgot", {"names": sorted(names)})
        self.events.pop(name, None)
        self._full.pop(name, None)

    def reconcile(self):
        changed, gone = set(), []
        try:   # outside the lock: reads the user's settings files
            expected = {n: claude.session_fingerprint(n, sessions.kind_of(e)) for n, e in sessions.registry().items()}
        except (OSError, ValueError) as e:
            print(f"grovyd: can't tell whether sessions are up to date: {e}", file=sys.stderr)
            expected = {}
        with self.lock:
            # Snapshot under the state lock: a snapshot taken outside it could be applied after a
            # newer hook event and mark a just-started session "exited".
            try:
                live = self.tmux_live()
            except RuntimeError as e:  # tmux unresponsive: skip this round rather than guess "exited"
                print(f"grovyd: reconcile skipped: {e}", file=sys.stderr)
                return
            reg = sessions.registry()
            readable = sessions.registry_readable()   # else {} means "can't tell", not "all forgotten"
            was, self.aliases = self.aliases, {a: n for n, v in reg.items() for a in (v.get("aliases") or [])}
            for name in set(reg) | set(live) | set(self.sessions):
                s = self._session(name)
                s["kind"] = sessions.kind_of(reg.get(name) or s)   # a session predating the SDK backend is "tui"
                if name in reg:
                    s["profile"] = reg[name].get("profile")
                    s["home"] = accounts.entry_home(reg[name])
                    s["cwd"] = s.get("cwd") or reg[name].get("cwd")
                    s["start_cwd"] = reg[name].get("cwd")   # where it was started: `cwd` follows Claude's `cd`
                    s["claude_session_id"] = s.get("claude_session_id") or reg[name].get("claude_session_id")
                    if name in expected:
                        outdated = name in live and reg[name].get("config") != expected[name]
                        if s.get("outdated") != outdated:
                            s["outdated"] = outdated
                            changed.add(name)
                if name not in live and s["state"] != "exited":
                    if s.get("scopes"):
                        gone.append((name, s["scopes"]))
                    self._expire_perms(name, "tmux session gone")
                    self._set(name, "exited", "tmux session gone")
                    self._record(name, "Exited", {"note": "tmux session no longer exists"})
                    self._fail_queued(name, "session exited before it was sent")
                    changed.add(name)
                elif name in live and s["state"] == "exited":
                    self._set(name, "starting", "process started")
                    changed.add(name)
                if name not in reg and name not in live and readable:
                    del self.sessions[name]  # forgotten (also by `grovy forget`, which only edits the registry)
                    self.live.pop(name, None)
                    if name not in self.aliases:   # (else it was renamed behind our back, and lives on under its new name)
                        self._tombstone(name, [a for a, n in was.items() if n == name])
                    changed.add(name)
            for pid in [k for k, p in self.perms.items()
                        if p["status"] not in ("pending", "deciding") and core.now() - p["created"] > 3600]:
                del self.perms[pid]
            for p in self.prompts:
                # An SDK session's built-in command can run for minutes with no UserPromptSubmit (it fires none): the
                # result frame is its receipt (store.turn_ended), so it gets the long timeout while its runner lives
                # (and is still reaped then: a lost turn_ended must not block the queue forever).
                sdk_up = p["session"] in live and (self.sessions.get(p["session"]) or {}).get("kind") == "sdk"
                limit = states.COMMAND_TIMEOUT if sdk_up or p.get("command") in ("clear", "compact") else CONFIRM_TIMEOUT
                if p["status"] == "injected" and core.now() - p["updated"] > limit:
                    p["status"], p["updated"] = "unconfirmed", core.now()
                    p["error"] = "no UserPromptSubmit seen; check the terminal"
                    changed.add(p["session"])
                    s = self.sessions.get(p["session"])
                    if s and s["state"] == "working" and s.get("injecting") == p["id"]:
                        # A bundled skill this Claude Code lacks prints "Unknown command" with no hook (verified
                        # 2.1.332) and leaves it idle; anything else unconfirmed is a real unknown.
                        if p.get("command") in commands.BUNDLED_SKILLS:
                            self._set(p["session"], "idle", "command not recognised")
                        else:
                            self._set(p["session"], "unknown", "prompt not confirmed")
                elif p["status"] == "queued" and p["session"] not in live:  # incl. forgotten sessions: never
                    # deliver into a future session that merely reuses the name
                    p["status"], p["error"], p["updated"] = "failed", "session not running", core.now()
                    changed.add(p["session"])
            if changed:
                self._save_state()
                self._save_prompts()
        for name in changed:
            self.publish(name)
        if self.oom:
            self._oom_check(gone)
        for name in list(self.sessions):
            self.try_deliver(name)

    def _oom_check(self, gone):
        """Outside the lock (systemd and journal calls): say when the OOM killer took a session, and keep new
        sessions' Claude out of its way."""
        for name, scopes in gone:
            if self.oom.killed(scopes):
                with self.lock:
                    self._record(name, "Killed", {"by": "oom"})
                    self._set(name, "exited", "killed by the out-of-memory killer")
                    self._save_state()
                self._notify(name, "error", "killed by the out-of-memory killer (memory pressure on this machine)")
                self.publish(name)
        try:
            pids = self.oom.pids()
        except Exception as e:  # never let this break reconciliation
            print(f"grovyd: oom guard: {e}", file=sys.stderr)
            return
        with self.lock:
            todo = [(n, pid) for n, pid in pids.items() if n in self.sessions and self.sessions[n].get("oom_pid") != pid]
        for name, pid in todo:
            scope = self.oom.scope(pid)
            scopes = [scope] if scope else []
            failed = False
            if scope and not scope.startswith("grovy-"):
                new = self.oom.protect(name, pid)
                if new:
                    scopes.append(new)
                else:   # not recorded as done (oom_pid): the next reconcile tries again, up to OOM_TRIES passes (each is
                    # up to three busctl calls: a permanent failure must not repeat them forever); the warning only once
                    tries = self._oom_tries[(name, pid)] = self._oom_tries.get((name, pid), 0) + 1
                    failed = tries < OOM_TRIES
                    if tries == 1:
                        print(f"grovyd: couldn't shield {name} from the OOM killer", file=sys.stderr)
            with self.lock:
                s = self.sessions.get(name)
                if s:
                    s["scopes"] = scopes
                    if not failed:
                        s["oom_pid"] = pid
                    self._save_state()
