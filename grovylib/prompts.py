"""The prompt queue: typing into idle sessions, steering busy ones, interrupting."""
import threading
import time
import uuid

from . import commands, core, sdkrun, states, tmuxctl


MAX_PROMPT = 100_000     # chars accepted for a browser prompt

FORCE_STALE = 60  # a "working" session silent this long may be force-typed into, if the user confirms

GOAL_CLEAR_WORDS = {"clear", "stop", "off", "reset", "none", "cancel"}  # /goal <one of these> removes the goal


def goal_arg(text):
    """The argument of a /goal command: '' for a bare `/goal` (a status view)."""
    m = commands.CMD_RE.match(text.lstrip())
    return text.lstrip()[m.end():].strip() if m else ""


RESUBMIT_EVERY = 2.0   # seconds between checks that a typed prompt was taken (see Prompts._watch_submit)
RESUBMIT_FOR = 24      # ...for this long: under manage.CONFIRM_TIMEOUT, after which the prompt is "unconfirmed"

STEER_MAX = 8000          # chars handed to Claude in one PostToolUse (longer messages wait for the turn's end)
STEER_INTRO = ("The user sent {what} from their phone (grovy) while you were working. {it} the user's own "
               "words, exactly as if they had typed {them} into the terminal; take {them} into account now:\n\n")


class Prompts:
    """The prompt queue: typing into idle sessions, steering busy ones, interrupting: part of Store."""

    # ------------------------------------------------------------ prompts
    def enqueue(self, name, text, force=False):
        if not isinstance(text, str) or not text.strip():
            return 400, "empty prompt"
        if len(text) > MAX_PROMPT:
            return 413, "prompt too long"
        lead = text.lstrip()  # Claude Code trims leading whitespace/newlines before parsing (verified)
        known = sdk_known = sdk = None
        if lead.startswith("/"):  # reads files (cached 30s), or asks the runner: not under the lock
            with self.lock:
                cwd = (self.sessions.get(name) or {}).get("cwd")
                profile = (self.sessions.get(name) or {}).get("profile")
                sdk = (self.sessions.get(name) or {}).get("kind") == "sdk"
            if sdk:   # claude itself says which commands it has (None: its runner doesn't answer)
                try:
                    sdk_known = {c["name"] for c in sdkrun.info(name)["commands"]}
                except RuntimeError:
                    pass
            else:
                known = {c["name"] for c in commands.commands_for(cwd, profile)}
        with self.lock:
            if name not in self.sessions:
                return 404, "unknown session"
            command = None
            if lead.startswith("!"):
                return 400, "Bash mode (!) isn't available from the phone. Ask Claude to run the command instead."
            if lead.startswith("/"):
                m = commands.CMD_RE.match(lead)
                command = m.group(1) if m else None
                if sdk:
                    if sdk_known is None:
                        return 409, "the session's runner isn't answering, so its commands aren't known"
                    if command and command.lower() in commands.SDK_REFUSED:
                        return 400, f"/{command} isn't available in this session. " + commands.SDK_REFUSED[command.lower()]
                    if not command or command not in sdk_known:
                        return 400, f"{lead.split()[0]} isn't a command this session knows."
                elif not command or command.lower() in commands.RESERVED_COMMANDS - commands.PHONE_SAFE or \
                        command not in known:
                    return 400, (f"{lead.split()[0]} can't be run from the phone (only skills, custom commands, "
                                 f"/clear, /compact, /goal and /reload-*). Use the terminal: grovy attach {name}.")
            p = {"id": uuid.uuid4().hex, "session": name, "text": text, "status": "queued", "force": force is True,
                 "command": command, "created": core.now(), "updated": core.now(), "error": None}
            self.prompts.append(p)
            self._save_prompts()
        self.publish(name)
        self.try_deliver(name)
        with self.lock:
            # "Type anyway" was confirmed for the state the user saw *now*. If it couldn't be typed
            # immediately, it becomes an ordinary queued prompt: a later uncertain state (e.g. an open
            # terminal dialog after a restart) must never inherit that consent.
            p["force"] = False
        return 200, p

    def interrupt(self, name):
        """Press Esc for the user: to interrupt Claude while it is working, or to dismiss a terminal
        dialog grovy can't answer from the phone (a `needs_input` with no phone-answerable request).
        Never into a pending permission or question -- that is answered in the UI, not escaped (an SDK session's
        interrupt is not a key press: it stops the turn and claude withdraws the request, so it is allowed there)."""
        with self.lock:  # held across the key press, so no permission can be registered in between
            s = self.sessions.get(name)
            if not s:
                return 404, "unknown session"
            sdk = s.get("kind") == "sdk"
            # (An SDK session's pending request is withdrawn by the interrupt: claude cancels it itself.)
            if s["state"] not in ("working", "needs_input") or (self._pending(name) and not sdk):
                return 409, f"nothing to interrupt (Claude is {s['state']})"
            # A main turn runs when the session is working, or a card of the main agent is open: a background agent's card
            # alone is not one (nothing would ever end "interrupting"). What follows acts only if this still holds.
            running = s["state"] == "working" or any(not c.get("_agent") for c in self._pending(name))
            turn0, inj0 = s.get("turn"), s.get("injecting")
            if not sdk:
                try:
                    self.key(name, "Escape")
                except Exception as e:
                    return 409, str(e)
                # Esc emits no hook. We pressed it, so say so instead of leaving a stale state.
                self._record(name, "Interrupted", {})
                if s["state"] == "working":   # no Stop will end this turn (Esc at a dialog may let it go on: keep that one)
                    s.pop("turn", None)
                self._set(name, "unknown", "interrupted from the phone")
                self._save_state()
        if sdk:
            # The runner's answer can take seconds (sdkrun.command waits on claude): never under the lock every session
            # shares. A permission opened meanwhile is withdrawn by claude itself (control_cancel_request).
            try:
                self.key(name, "Escape")
            except Exception as e:
                return 409, str(e)
            with self.lock:
                self._record(name, "Interrupted", {})
                # (claude cancelled them; usually already gone) Only the main agent's: a background agent's card is its own
                self._expire_perms(name, "interrupted from the phone", main_only=True)
                # The result frame says when the turn really ended (store.turn_ended): until then it is still
                # working. Not if it ended meanwhile (a Stop hook, or the result frame, and a queued prompt started):
                # nothing would ever end "interrupting", and the _set would abort the delivery in flight.
                if running and s["state"] in ("working", "needs_input") and s.get("turn") is turn0 \
                        and s.get("injecting") == inj0:
                    self._set(name, "working", "interrupting")
                self._save_state()
        self.publish(name)
        return 200, "interrupted"

    def cancel_prompt(self, pid):
        """Cancel a queued prompt, or withdraw an SDK session's delivered one that Claude has not read yet."""
        with self.lock:
            p = next((x for x in self.prompts if x["id"] == pid), None)
            if p is None:
                return 404, "unknown prompt"
            name = p["session"]
            if pid in self.withdrawing:
                return 409, "already being withdrawn"
            delivered = p["status"] != "queued"
            if not delivered:
                p["status"], p["updated"] = "cancelled", core.now()
                self._save_prompts()
            elif not (p["status"] == "injected" and p.get("typed") and not p.get("command") and self._is_sdk(name)):
                return 409, f"prompt is {p['status']}"
            else:
                self.withdrawing.add(pid)   # (in memory: a daemon restart forgets it, with the call)
        if delivered:   # only claude knows whether it has read it, and the runner's answer is never awaited under the lock
            try:
                r = self.unsend(name, str(uuid.UUID(pid)))
            except Exception as e:
                if "unknown command" in str(e):   # a runner started before withdrawing existed
                    e = "this session was started before withdrawing existed: use \u22ef \u2192 Update session"
                return 409, f"couldn't withdraw it: {e}"
            finally:
                with self.lock:
                    self.withdrawing.discard(pid)
            if r.get("cancelled") is not True:
                return 409, "Claude has already read it"
            with self.lock:
                # Claude dropped it, so whatever the prompt became while we asked (the reaper's `unconfirmed`, a hook that
                # matched its text: `submitted`) it was not read.
                if p["status"] in ("injected", "unconfirmed", "submitted"):
                    p["status"], p["updated"] = "cancelled", core.now()
                    self._save_prompts()
                s = self.sessions.get(name)
                # Nothing changed the state since this delivery set it (`injecting` is still ours): the delivery's
                # "working" is no longer true unless the runner says claude is running a turn.
                if s and s["state"] == "working" and s.get("injecting") == pid:
                    st = r.get("state")
                    self._set(name, "idle" if st == "idle" else "working" if st == "running" else "unknown",
                              "message withdrawn" if st in ("idle", "running") else
                              "message withdrawn; Claude's state is unknown")
                    self._save_state()
        self.publish(name)
        self.try_deliver(name)
        return 200, "cancelled"

    def untake_steers(self, ids):
        """Steered prompts whose hook reply reached nobody go back to the queue (the next tool call or the turn's end
        delivers them)."""
        with self.lock:
            back = [p for p in self.prompts if p["id"] in ids and p["status"] == "steered"]
            for p in back:
                p["status"], p["updated"] = "queued", core.now()
            if back:
                self._save_prompts()
        if back:
            self.publish(back[0]["session"])

    def take_steers(self, name, ids=None):
        """Steering: messages queued while Claude works are handed to it by the hook of the main agent's next tool
        call (PostToolUse additionalContext), with no keystrokes, so nothing can land in a dialog. Verified with
        Claude Code 2.1.325, Haiku and Opus: Claude acts on them mid-turn. The leading run of queued plain messages
        goes, in order; a queued slash command (and everything after it) waits for the turn's end, as does a turn
        that ends before any tool call: then try_deliver types them as usual. Returns the context text or None."""
        name = self._canon(name)
        with self.lock:
            s = self.sessions.get(name)
            if not s or s["state"] == "exited":
                return None
            take, size = [], 0
            for p in self.prompts:
                if p["session"] != name or p["status"] != "queued":
                    continue
                if p.get("command") or size + len(p["text"]) > STEER_MAX:
                    break
                take.append(p)
                size += len(p["text"])
            if not take:
                return None
            for p in take:
                if ids is not None:
                    ids.append(p["id"])
                p["status"], p["updated"] = "steered", core.now()
                self._record(name, "Steered", {"prompt": core.clip(p["text"]), "sent": p["created"]})
            self._save_prompts()
        self.publish(name)
        one = len(take) == 1
        intro = STEER_INTRO.format(what="this message" if one else f"these {len(take)} messages",
                                   it="It is" if one else "They are", them="it" if one else "them")
        return intro + "\n\n---\n\n".join(p["text"] for p in take)

    def _fail_queued(self, name, why):
        """Queued prompts belong to the session instance that was running when they were queued."""
        for p in self.prompts:
            if p["session"] == name and p["status"] == "queued":
                p["status"], p["error"], p["updated"] = "failed", why, core.now()
        self._save_prompts()

    def _confirm_prompt(self, name, text):
        t = core.squash(text)
        order = sorted((p for p in self.prompts if p["session"] == name), reverse=True,
                       key=lambda p: (p["status"] == "injected", p["created"]))  # the one in flight first
        for p in order:
            if p["status"] in ("injected", "unconfirmed") and \
                    (core.squash(p["text"]) == t or core.squash(p["text"])[:200] == t[:200]):
                p["status"], p["updated"] = "submitted", core.now()
                self._save_prompts()
                return p
        return None

    def try_deliver(self, name):
        """Type the oldest queued prompt into the session, if and only if that is known to be safe."""
        with self.lock:
            s = self.sessions.get(name)
            if not s or self._pending(name):
                return
            mine = [p for p in self.prompts if p["session"] == name]
            if any(p["status"] == "injected" for p in mine):
                return  # one in flight at a time
            queued = [p for p in mine if p["status"] == "queued"]
            if not queued:
                return
            p = queued[0]
            # Uncertain states are only typed into when the user explicitly confirmed this prompt.
            if s["state"] not in states.INPUT_STATES and not (p.get("force") and self._forceable(s)):
                return
            # Persist "injected" BEFORE typing: a crash after this point can never cause a second send.
            p["status"], p["updated"] = "injected", core.now()
            self._set(name, "working", states.DELIVERY_ACTIVITY.get(p.get("command"), states.DELIVERY_ACTIVITY[None]))
            s["injecting"] = p["id"]   # this exact prompt is being typed now; any later _set clears it (see _still_safe)
            self._apply_goal(name, p)
            self._save_prompts()
            self._save_state()
        self.publish(name)
        threading.Thread(target=self._paste, args=(p,), daemon=True).start()

    def _still_safe(self, p):
        """Asked by the typing loop between chunks and before Enter: a reason to stop, or None."""
        with self.lock:
            s = self.sessions.get(p["session"])
            if p["status"] != "injected":
                return "the prompt was cancelled"
            if self._pending(p["session"]):
                return "Claude opened a permission request while the prompt was being typed"
            # We alone set `injecting` to this prompt's id (try_deliver), and any other state change clears it (_set).
            # So this is an unambiguous "still us typing" token, not an inference from the display activity string.
            if not s or s["state"] != "working" or s.get("injecting") != p["id"]:
                return "Claude started something else while the prompt was being typed"
        return None

    def _paste(self, p):
        aborted = no_turn = False
        try:
            # An SDK session's plain prompt carries its id, the handle to withdraw it until Claude reads it (cancel_prompt).
            mid = {} if p.get("command") or not self._is_sdk(p["session"]) else {"mid": str(uuid.UUID(p["id"]))}
            self.paste(p["session"], p["text"], bool(p.get("command")), abort=lambda: self._still_safe(p), **mid)
            err = None
        except tmuxctl.PasteAborted as e:  # never pressed Enter; the partial text may be left in the input
            err, aborted = str(e), True
        except Exception as e:  # tmux failure, session gone, pane reused...
            err = str(e)
        with self.lock:
            if not err and p["status"] == "injected":
                p["typed"] = core.now()  # Enter pressed: Claude Code has it; its hook (the read receipt) may come much later
                cur = self.sessions.get(p["session"]) or {}
                if not p.get("command") and cur.get("injecting") == p["id"]:
                    # Sent, not read (mid-turn, Claude reads it at its next tool call). UserPromptSubmit replaces it.
                    cur["activity"] = states.QUEUED_ACTIVITY
                if self._no_turn(p) and not (self.sessions.get(p["session"]) or {}).get("kind") == "sdk":
                    # no hook will ever confirm it: the Enter is the receipt, go back to idle. (An SDK session's
                    # runner says when the command finished: store.turn_ended.)
                    p["status"], p["updated"], no_turn = "submitted", core.now(), True
                    done = ("goal cleared" if goal_arg(p["text"]) else "goal status") if p["command"] == "goal" \
                        else "ran /" + p["command"]
                    s = self.sessions.get(p["session"])
                    if s and s["state"] == "working" and s.get("injecting") == p["id"]:  # not if a dialog/turn took over
                        self._set(p["session"], "idle", done)
                    if p["command"] in commands.NO_TURN:
                        commands._cmd_cache.clear()   # a reload exists to pick up new skills: don't serve the stale list
            if err and p["status"] == "injected":
                p["status"], p["updated"] = "failed", core.now()
                if aborted and (self.sessions.get(p["session"]) or {}).get("kind") == "sdk":
                    p["error"] = err + ". It was not sent."   # (nothing is typed: no terminal input to check)
                else:
                    p["error"] = (err + ". Enter was not pressed; part of it may be left in the terminal input "
                                  "(check it: grovy attach " + p["session"] + ")") if aborted else err
                if not aborted:
                    self._set(p["session"], "unknown", f"prompt delivery failed: {err}")
            self._save_prompts()
        self.publish(p["session"])
        if no_turn:
            self.try_deliver(p["session"])   # no confirming hook will drive it: deliver anything queued behind it
        elif not err and not p.get("command") and not (self.sessions.get(p["session"]) or {}).get("kind") == "sdk":
            self._watch_submit(p)   # a TUI-only problem: an SDK session's runner writes the whole message, no Enter

    def _watch_submit(self, p):
        """Claude Code drops an Enter pressed while it is still starting up (2.1.337: for several seconds after its
        SessionStart hook), leaving the text in its input box. Until UserPromptSubmit confirms the prompt, check
        every few seconds and, if our text is still sitting in the input box, press Enter again. The same safety
        gate as typing applies (`_still_safe`), and a box that no longer holds our text means Claude took it."""
        deadline = time.monotonic() + RESUBMIT_FOR
        while time.monotonic() < deadline:
            time.sleep(RESUBMIT_EVERY)
            if self._still_safe(p):   # confirmed (no longer "injected"), cancelled, a dialog, a new turn...
                return
            try:
                if not self.resubmit(p["session"], p["text"]):
                    return
            except Exception:   # tmux failure, session gone: the confirmation watchdog reports it
                return

    def _apply_goal(self, name, p):
        """Track the goal the phone shows: delivering /goal <condition> sets it; /goal clear (and the other
        clear words), or /clear, removes it. Phone-side and best-effort: a goal set or finished in the terminal
        isn't reflected, and the evaluator meeting it doesn't clear this. Call under the lock."""
        cmd = p.get("command")
        if cmd == "clear":
            self.sessions[name]["goal"] = None
            return
        if cmd != "goal":
            return
        arg = goal_arg(p["text"])
        if not arg:
            return  # "/goal" alone shows status; it doesn't change the goal
        self.sessions[name]["goal"] = None if arg.lower() in GOAL_CLEAR_WORDS else arg

    def _no_turn(self, p):
        """True for /reload-plugins and /reload-skills (synchronous, no hook; verified 2.1.332) and for a /goal that
        clears the goal or just shows status (not /goal <condition>). Claude Code
        handles these synchronously and fires NO hook (verified 2.1.332): unlike /goal <condition> (which
        fires UserPromptSubmit) and /clear, /compact (which fire SessionStart), nothing would ever confirm
        one. Left to the normal path grovy keeps the prompt "injected" and the session falsely "working"
        until the confirm-timeout reaper flips it to "unknown" with an error -- jamming the Clear button and
        any goal queued behind it. The Enter we press is the only receipt there will be."""
        if p.get("command") in commands.NO_TURN:
            return True
        if p.get("command") != "goal":
            return False
        arg = goal_arg(p["text"])
        return not arg or arg.lower() in GOAL_CLEAR_WORDS

    def _forceable(self, s):
        """unknown, or working but silent (e.g. turn interrupted with Esc: Claude emits no hook)."""
        return s["state"] == "unknown" or (
            s["state"] == "working" and core.now() - (s.get("last_event") or 0) > FORCE_STALE)
