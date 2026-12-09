"""Start, resume, rename, restart, stop and forget sessions; reconcile with tmux."""
import sys
import time

from . import claude, core, newproject, projects, sessions, states


CONFIRM_TIMEOUT = 30     # seconds for UserPromptSubmit to confirm an injected prompt
PINS_MAX = 200           # pinned sessions kept (another machine's, pinned here, can't be cleaned up when it goes)


class PinsFull(Exception):
    pass


def pin_name_ok(name):
    """A name a pin may hold: this machine's session, or another machine's as MACHINE:NAME (peers.py)."""
    machine, _, local = name.rpartition(":")
    return core.valid_name(local) and (not machine or core.valid_name(machine))


class Lifecycle:
    """tmux/claude side effects for phone-initiated lifecycle actions (swappable in tests)."""

    @staticmethod
    def trusted_projects():
        return projects.trusted_projects()

    @staticmethod
    def start(name, path, extra, grants=None, starter=None):
        sessions.start_session(name, path, extra, grants=grants, starter=starter)
        sessions.check_started(name, path, extra)

    @staticmethod
    def accept_trust(name, path):
        newproject.accept_trust(name, path)

    @staticmethod
    def resume(name, fresh=False):
        return sessions.resume_session(name, fresh)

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
    def conversations(self, path):
        """Past conversations in a trusted folder, each marked with where it's currently open, if anywhere."""
        if not isinstance(path, str) or path not in self.lifecycle.trusted_projects():
            return 400, "pick one of the listed folders"
        convs = self.lifecycle.conversations(path)
        live_ccs = self._live_ccs_conversations()
        live_any = self.lifecycle.live_conversations()
        for c in convs:
            c["open_in"] = ("grovy:" + live_ccs[c["id"]]) if c["id"] in live_ccs else \
                ("terminal" if c["id"] in live_any else None)
        return 200, convs

    def _live_ccs_conversations(self):
        live = self.tmux_live()
        with self.lock:
            return {s["claude_session_id"]: n for n, s in self.sessions.items()
                    if n in live and s.get("claude_session_id") and s.get("state") != "exited"}

    def create(self, name, path, ask, resume=None, fork=False, model=None, extra_args=None, grants=None, any_folder=False,
               reuse=False, starter=None):
        """New session from the phone: only in a folder Claude already trusts (no blocking trust dialog).
        With resume=<conversation id>, continue (or, with fork, copy) a past conversation from that folder.
        With model, the session keeps that model (`--model`, remembered for resume/Update) over ⚙ → Model's.
        session.new (corecmds) from a terminal (`grovy new`) also passes claude's own arguments (`extra_args`), the
        session's own grants, and any_folder: any existing folder (Claude asks its trust question in the terminal).
        `starter`: the session that asked for it (sessions.start_session); None (you, a local caller): none."""
        if not core.valid_name(name):
            return 400, "name: letters, digits, - and _ (max 32)"
        if not isinstance(path, str) or not (path in self.lifecycle.trusted_projects() or (any_folder and resume is None)):
            return 400, "pick one of the listed folders"
        reg = sessions.registry()
        # reuse: `grovy new NAME` on a stopped session's name starts it afresh under that name (start_session keeps
        # its sessions.json entry: created, conversation id, grants), as it always did; never a running one
        if sessions.name_in_use(reg, name) and not (reuse and name in reg and name not in self.tmux_live()):
            return 409, f"the name {name} is taken (by a session or a renamed session's old name)"
        extra = ["--permission-mode", "default"] if ask is True else []
        if model not in (None, ""):
            if not isinstance(model, str) or not claude.MODEL_RE.fullmatch(model):
                return 400, "not a model name"
            extra += ["--model", model]
        if resume is not None:
            if not isinstance(resume, str) or resume not in {c["id"] for c in self.lifecycle.conversations(path)}:
                return 400, "unknown conversation for this folder"
            live_ccs = self._live_ccs_conversations()
            if resume in live_ccs:
                return 409, f"already open in session {live_ccs[resume]}"
            if resume in self.lifecycle.live_conversations() and fork is not True:
                return 409, "this conversation is open in another terminal: fork a copy instead"
            extra += ["--resume", resume] + (["--fork-session"] if fork is True else [])
        extra += list(extra_args or [])
        try:
            more = dict({"grants": grants} if grants is not None else {}, **({"starter": starter} if starter else {}))
            self.lifecycle.start(name, path, extra, **more)
        except (ValueError, RuntimeError) as e:
            return 409, str(e)
        self.reconcile()
        return 200, "started"

    def resume(self, name, fresh=False):
        try:
            msg = self.lifecycle.resume(name, fresh=True) if fresh else self.lifecycle.resume(name)
        except (ValueError, RuntimeError) as e:
            return 409, str(e)
        self.reconcile()
        return 200, msg

    def rename(self, old, new, if_version=None):
        """Rename a session (live or ended) and move everything the daemon holds for it. `if_version`: only if its
        version (session:NAME) is still that (an ask's OK), checked under the lock."""
        if not isinstance(new, str) or not core.valid_name(new):
            return 400, "name: letters, digits, - and _ (max 32)"
        with self.lock:  # held across the tmux rename so no reconcile sees a half-renamed session
            old = self._canon(old)
            if old not in self.sessions:
                return 404, "unknown session"
            why = if_version is not None and self.objects.check_version(if_version, "session:" + old)
            if why:
                return 409, why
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
                for p in self.prompts + self.sidequeries + list(self.perms.values()) + list(self.pages.values()):
                    if p["session"] == old:
                        p["session"] = new
                self._save_pages()
                if old in self.pins:   # the pin follows the session
                    self.pins = [new if n == old else n for n in self.pins if n != new]
                    self._save_pins()
                if old in self.issues:
                    self.issues[new] = self.issues.pop(old)
                    self._save_issues()
                self.aliases = {a: (new if n == old else n) for a, n in self.aliases.items()}
                self.aliases[old] = new
                self.aliases.pop(new, None)
                self._record(new, "Renamed", {"from": old, "to": new})
                self.objects.touch("session:" + old, "session:" + new)
                self._save_state()
                self._save_prompts()
        if self.rules is not None and new != old:
            self.rules.renamed(old, new)   # its rules follow it
        self.publish(old)
        self.publish(new)
        self._sync_socks()   # its new name's socket (the old one stays, for the Claude that still says it)
        return 200, new

    def restart(self, name, force=False):
        """"Update": stop + resume in one step, so the session picks up new grovy settings (hooks, status line).
        Without force, only when nothing can be cut off: Claude idle, no background tasks, no pending request,
        no prompt in flight. force=True is the user's explicit, one-time "update anyway": what was running is
        cut off (the conversation itself is resumed)."""
        with self.lock:
            s = self.sessions.get(name)
            if not s:
                return 404, "unknown session"
            if s["state"] == "exited":
                return 409, "the session has ended: use Resume"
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
        code, msg = self.resume(name)
        return (200, "updated: " + msg) if code == 200 else (code, "stopped, but resume failed: " + msg)

    def forget(self, name, if_version=None):
        """Remove an ended session from the list (its conversation stays resumable from ＋). `if_version`: only if its
        version is still that (an ask's OK)."""
        if if_version is not None:   # (a quick answer; checked again below, where it is removed)
            with self.lock:
                why = self.objects.check_version(if_version, "session:" + name)
            if why:
                return 409, why
        if name in self.tmux_live():
            return 409, f"{name} is still running; stop it first"
        if name in self.issues:   # its worktree and branch would be left with no way to finish or discard them
            if self.issues[name].get("tag"):
                return 409, f"{name} belongs to the {self.issues[name]['tag']} plugin: close it from there"
            return 409, f"{name} is an issue: open it and use ⋯ → Finish issue (or Discard) instead"
        # One critical section from the version check to the removal (Store.lock, then the registry's: rename's
        # order): an ask's OK can't remove a session of this name that changed after the check.
        with self.lock:
            why = None if if_version is None else self.objects.check_version(if_version, "session:" + name)
            if why:
                return 409, why
            with sessions.registry_locked() as reg:
                known = reg.pop(name, None) is not None
            if not known and name not in self.sessions:
                return 404, "unknown session"
            self.sessions.pop(name, None)
            self.live.pop(name, None)
            self.objects.touch("session:" + name)
            self._save_state()
            for pid in [k for k, p in self.pages.items() if p["session"] == name]:
                self._drop_page(pid)
            if name in self.pins:   # a later session that reuses the name starts unpinned
                self.pins.remove(name)
                self._save_pins()
        if self.rules is not None:
            self.rules.forgotten(name)   # before a new session can take its name (and its rules)
        self.publish(name)
        self._sync_socks()
        return 200, "removed"

    def _tidy_pins(self, known):
        """This machine's pins follow renames (an old name becomes the new one) and go with sessions that no longer
        exist (`known`: the names that do). Another machine's go once that machine is no longer in peers.json (only
        when peers.json was read without a problem: a broken file must not wipe them). Returns whether they changed."""
        p = getattr(self, "peers", None)
        machines = None if p is None or getattr(p, "problems", None) else set(p.peers)
        out = []
        for n in self.pins:
            n = n if ":" in n else self.aliases.get(n, n)
            ok = (machines is None or n.partition(":")[0] in machines) if ":" in n else n in known
            if ok and n not in out:
                out.append(n)
        changed, self.pins = out != self.pins, out
        return changed

    def move_pin(self, old, new):
        """Another machine's session was renamed through this hub (peers.py): its pin, kept here, follows it."""
        with self.lock:
            if old not in self.pins or old == new:
                return
            self.pins = [new if n == old else n for n in self.pins if n != new]
            self._save_pins()
        self.publish(new)

    def set_pinned(self, name, pinned):
        """Pin a session to the top of the list (or unpin it). `name` is canonical: this machine's session, or
        another machine's (MACHINE:NAME), whose pin is kept here, where it is shown. Returns whether it changed."""
        with self.lock:
            if (name in self.pins) == bool(pinned):
                return False
            if pinned:
                if len(self.pins) >= PINS_MAX:   # never by dropping someone else's
                    raise PinsFull(f"{PINS_MAX} sessions are pinned already: unpin one first")
                self.pins = self.pins + [name]
            else:
                self.pins.remove(name)
            self._save_pins()
        self.publish(name)
        return True

    def _save_pins(self):
        core.atomic_write_json(self.pins_path, self.pins)

    def kill(self, name, if_version=None):
        try:
            if if_version is not None:   # an ask's OK was for that session as it was (not a new one of the same name)
                with self.lock:   # held across the (bounded) tmux kill, as rename holds it: checked where it's done
                    why = self.objects.check_version(if_version, "session:" + name)
                    if why:
                        return 409, why
                    self.lifecycle.kill(name)
            else:
                self.lifecycle.kill(name)
        except (ValueError, RuntimeError) as e:
            return 409, str(e)
        self.reconcile()
        return 200, "stopped"

    # ------------------------------------------------------------ reconciliation
    def reconcile(self):
        changed, gone, forgotten = set(), [], []
        try:   # outside the lock: reads the user's settings files
            expected = {n: claude.session_fingerprint(n) for n in sessions.registry()}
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
            self.aliases = {a: n for n, v in reg.items() for a in (v.get("aliases") or [])}
            if self._tidy_pins(set(reg) | set(live) | set(self.sessions)):   # a rename grovyd didn't do (daemon down)
                self._save_pins()
            for name in set(reg) | set(live) | set(self.sessions):
                s = self._session(name)
                if name in reg:
                    sid = reg[name].get("created")
                    if s.get("sid") is not None and sid is not None and sid != s["sid"]:
                        # another session took this name between two looks (grovy forget + grovy new): nothing
                        # given or made for the old one (an ask's OK, its rules) may reach this one
                        self.objects.touch("session:" + name)
                        forgotten.append((name, sid))
                    s["sid"] = sid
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
                if name not in reg and name not in live:
                    del self.sessions[name]  # forgotten (grovy forget edits sessions.json: the daemon sees it here)
                    self.objects.touch("session:" + name)
                    forgotten.append((name, None))
                    changed.add(name)
                    if name in self.pins:   # (grovy forget): a later session that reuses the name starts unpinned
                        self.pins.remove(name)
                        self._save_pins()
            for pid in [k for k, p in self.perms.items()
                        if p["status"] not in ("pending", "deciding") and core.now() - p["created"] > 3600]:
                del self.perms[pid]
            for p in self.prompts:
                limit = states.COMMAND_TIMEOUT if p.get("command") in ("clear", "compact") else CONFIRM_TIMEOUT
                if p["status"] == "injected" and core.now() - p["updated"] > limit:
                    p["status"], p["updated"] = "unconfirmed", core.now()
                    p["error"] = "no UserPromptSubmit seen; check the terminal"
                    changed.add(p["session"])
                    s = self.sessions.get(p["session"])
                    if s and s["state"] == "working" and s.get("injecting") == p["id"]:
                        self._set(p["session"], "unknown", "prompt not confirmed")
                elif p["status"] == "queued" and p["session"] not in live:  # incl. forgotten sessions: never
                    # deliver into a future session that merely reuses the name
                    p["status"], p["error"], p["updated"] = "failed", "session not running", core.now()
                    changed.add(p["session"])
            if changed:
                self._save_state()
                self._save_prompts()
        if self.rules is not None:   # (outside the lock) the old session's rules are disabled
            for name, keep in forgotten:
                self.rules.forgotten(name, keep)
        for name in changed:
            self.publish(name)
        self._sync_socks(reg)
        self._stale_starting(reg, live)
        if self.oom:
            self._oom_check(gone)
        for name in list(self.sessions):
            self.try_deliver(name)

    @staticmethod
    def _stale_starting(reg, live):
        """A `starting` mark (sessions.start_session) left by a start that died between marking the entry and
        rewriting it (a crash, a kill): once it is old and tmux runs nothing of that name, no process can be
        mis-described by the old entry, so it goes (else the session is refused exec for ever)."""
        try:
            stale = [n for n, v in reg.items() if isinstance(v, dict) and n not in live
                     and isinstance(v.get("starting"), (int, float))
                     and time.time() - v["starting"] > sessions.STARTING_STALE]
            if stale:
                sessions.clear_starting(stale, live)
        except Exception as e:   # never take reconcile down with it
            print(f"grovyd: stale starting marks: {type(e).__name__}: {e}", file=sys.stderr)

    def _sync_socks(self, reg=None):
        """Open a socket for every registered session and each old name it still answers to; close the rest."""
        if self.socks is None:
            return
        try:
            reg = sessions.registry() if reg is None else reg
            self.socks.sync({n for k, v in reg.items() for n in [k, *(v.get("aliases") or [])] if core.valid_name(n)})
        except Exception as e:   # never take reconcile down with it
            print(f"grovyd: session sockets: {type(e).__name__}: {e}", file=sys.stderr)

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
            if scope and not scope.startswith("grovy-"):
                new = self.oom.protect(name, pid)
                if new:
                    scopes.append(new)
                else:
                    print(f"grovyd: couldn't shield {name} from the OOM killer", file=sys.stderr)
            with self.lock:
                s = self.sessions.get(name)
                if s:
                    s["oom_pid"], s["scopes"] = pid, scopes
                    self._save_state()
