"""Permission requests and questions: waiting for the user's decision, never guessing one."""
import json
import re
import select
import threading
import time
import uuid

from . import core


MAX_REVIEW = 512 * 1024   # bytes of tool input shown for approval; beyond that, approve in the terminal (an SDK session
                          # has none: the card then offers only Deny)

PERM_TIMEOUT = core.PERMISSION_TIMEOUT

QUESTION_TOOL = "AskUserQuestion"
PLAN_TOOL = "ExitPlanMode"
# Claude Code's "ready to execute?" dialog (verified 2.1.325) is not closed by a hook allow: it must be answered in the
# terminal. Its options are numbered, so the phone presses the number of the option it finds on the screen whose text
# says what the user chose (never a fixed number: the options differ by version and mode).
PLAN_QUESTION = "Would you like to proceed?"
PLAN_CHOICES = {"auto": "use auto mode", "manual": "manually approve edits"}   # text of the option ("Yes, and use auto mode")
PLAN_GONE_READS = 2   # consecutive screen reads without the dialog before a pressed option is believed
PLAN_SETTLE = 3.0   # seconds a pressed plan option gets to make the dialog go away before we say it didn't take
# Hook events of the main agent that prove it is past a pending ExitPlanMode (it blocks the turn): a tool finished,
# the turn ended. (A request for another tool is checked in open_permission. PreToolUse isn't one: grovy doesn't
# register that hook, `claude.HOOK_EVENTS`, so it never arrives.)
PLAN_MOVED_ON = ("PostToolUse", "Stop", "StopFailure")
# An SDK session has no dialog to press a number in: the plan choice is the permission mode claude leaves plan mode for
# (the two options' own meaning in the TUI: "use auto mode" and "manually approve edits" = the default mode).
SDK_PLAN_MODES = {"auto": "auto", "manual": "default"}
MESSAGE_MAX = 2000  # characters of feedback a phone may attach to a deny

# Sent to Claude when the phone doesn't decide in time and the fallback is "park": decline, don't work around
# it, and wind down so the turn ends and the session goes idle (phone-answerable) rather than blocking.
AWAY_DECLINE = (
    "The user was asked to decide this from their phone (grovy), but they are away and did not answer in "
    "time, and they have no terminal to answer in. grovy has automatically declined on their behalf so the "
    "conversation is not left blocked. Do not take irreversible or destructive actions, and do not try to "
    "work around this. Wind down safely and end your turn: your request stays in the conversation, and the "
    "user will read it and reply when they are back.")


def _questions(inp):
    qs = inp.get("questions") if isinstance(inp, dict) else None
    return [q for q in qs if isinstance(q, dict) and isinstance(q.get("question"), str)] if isinstance(qs, list) else []


def _check_answers(inp, answers):
    """Every question needs a non-empty string answer; nothing else is accepted."""
    qs = _questions(inp)
    if not isinstance(answers, dict) or set(answers) != {q["question"] for q in qs}:
        return "answers must cover exactly the questions asked"
    for v in answers.values():
        if not isinstance(v, str) or not v.strip() or len(v) > 4000:
            return "each answer must be non-empty text (max 4000 chars)"
    return None


def plan_option(screen, choice):
    """The number of the option of Claude's plan dialog that says `choice` ("auto"/"manual"), or None. Only the dialog
    itself counts, not the plan or output above it (Claude's own text): the lines after the last question, which must
    be one block of numbered options with exactly one highlighted (❯), exactly one of them saying `choice`."""
    want = PLAN_CHOICES.get(choice)
    lines = screen.splitlines()
    asked = [i for i, line in enumerate(lines) if PLAN_QUESTION in line]
    if not want or not asked:
        return None
    options = []   # (number, highlighted, text)
    for line in lines[asked[-1] + 1:]:
        m = re.match(r"\s*(❯\s*)?(\d+)\.\s+(.*\S)\s*$", line)
        if m:
            options.append((m.group(2), bool(m.group(1)), m.group(3)))
        elif options and line.strip():
            break   # the block ended (a footer line, say): what follows isn't part of it
    found = [n for n, _, text in options if want in text]
    if sum(1 for _, hot, _ in options if hot) != 1 or len(found) != 1:
        return None
    return found[0]


def _why(payload):
    """Why claude is asking (SDK sessions: the `can_use_tool` request's `decision_reason` and `blocked_path`), as one
    short line for the card, or None. `decision_reason` is text, or an object with a `reason`; anything else is ignored.
    Each part is clipped on its own (marked as clipped), so a long reason can't push the path out."""
    r, path = payload.get("decision_reason"), payload.get("blocked_path")
    r = r.get("reason") if isinstance(r, dict) else r
    parts = [core.clip(r.strip(), 300) if isinstance(r, str) else "",
             "Path: " + core.clip(path.strip(), 200) if isinstance(path, str) and path.strip() else ""]
    return " · ".join(x for x in parts if x) or None


def _public(p):
    """A live request as the browser sees it: the full tool input (not the clipped log copy) when it
    fits, otherwise flagged so the UI refuses to let the user approve what it can't show."""
    d = {k: v for k, v in p.items() if not k.startswith("_")}
    raw = p.get("_input")
    if raw is not None:
        fits = len(json.dumps(raw, ensure_ascii=False)) <= MAX_REVIEW
        d["tool_input"], d["truncated"] = (raw if fits else p["tool_input"]), not fits
    return d


class Permissions:
    """Permission requests and questions waiting on the user: part of Store."""

    # ------------------------------------------------------------ permissions
    def _pending(self, name):
        return [p for p in self.perms.values() if p["session"] == name and p["status"] == "pending"]

    def open_permission(self, name, payload):
        name = self._canon(name)
        pid = uuid.uuid4().hex
        with self.lock:
            if payload.get("tool_name") != PLAN_TOOL:
                self._expire_plans(name, payload)
            sdk = (self.sessions.get(name) or {}).get("kind") == "sdk"
            if sdk and payload.get("tool_use_id"):
                # the runner asks again after a daemon restart: the same request is one card, never two
                for old in self._pending(name):
                    if old.get("tool_use_id") == payload["tool_use_id"]:
                        old["decision"], old["status"], old["_note"] = None, "expiring", "asked again"
                        old["_ev"].set()
            raw = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
            p = {"id": pid, "session": name, "claude_session_id": payload.get("session_id"),
                 "tool_name": str(payload.get("tool_name", "?")), "tool_input": core.clip(raw),
                 "created": core.now(), "status": "pending",
                 "decision": None, "answers": None, "_input": raw, "_ev": threading.Event(),
                 "_agent": payload.get("agent_id")}   # a background agent's request is not the main turn's
            # An SDK request waits as long as it takes (claude waits too; nobody is at a terminal to fall back to):
            # no expiry, no timeout fallback. `sdk` tells the page.
            p["expires"] = None if sdk else core.now() + PERM_TIMEOUT
            if sdk:
                p["sdk"], p["tool_use_id"] = True, payload.get("tool_use_id")
                why = _why(payload)
                if why:
                    p["why"] = why
            p["kind"] = "question" if p["tool_name"] == QUESTION_TOOL and _questions(raw) else "permission"
            self._record(name, "PermissionRequest", {"id": pid, "tool_name": p["tool_name"], "kind": p["kind"],
                                                      "tool_input": p["tool_input"]}, p["claude_session_id"])
            what = ("question: " + str(_questions(raw)[0].get("header") or "Claude asks")) if p["kind"] == "question" \
                else f"permission: {p['tool_name']}"
            self._set(name, "needs_input", what)
            self._save_state()
            self.perms[pid] = p  # only once logged: a failure above can't leave a phantom pending request
        self.publish(name)
        self._notify(name, "input", what)
        return p

    def decide(self, pid, decision, answers=None, message=None):
        """Browser decision. First valid decision wins; anything else is rejected.

        Permissions take allow/deny. Questions (AskUserQuestion) take "answer" with
        {question text: answer}, delivered as updatedInput.answers, or "deny" to skip.
        """
        if decision not in ("allow", "deny", "answer"):
            return 400, "decision must be allow, deny or answer"
        with self.lock:
            p = self.perms.get(pid)
            if not p:
                return 404, "unknown permission request"
            if p["status"] != "pending":
                return 409, f"already {p['status']}" + (f" ({p['decision']})" if p["decision"] else "")
            if p["expires"] is not None and core.now() > p["expires"]:
                return 409, "expired"
            reply, feedback = {"decision": decision}, None
            if p["kind"] == "question":
                if decision == "allow":
                    return 400, "answer the question (or skip it)"
                if decision == "answer":
                    err = _check_answers(p["_input"], answers)
                    if err:
                        return 400, err
                    p["answers"] = answers
                    reply = {"decision": "allow", "updated_input": {**p["_input"], "answers": answers}}
                else:
                    reply["message"] = ("The user skipped this question from their phone. "
                                        "Continue with your best judgment.")
            elif decision == "answer":
                return 400, "not a question"
            elif decision == "allow" and p["tool_name"] == PLAN_TOOL:
                return 400, "a plan can't be allowed this way: approve it with the plan card (plan-mode extension)" \
                    + ("" if p.get("sdk") else " or in the terminal") + ", or reject it"
            elif decision == "deny" and isinstance(message, str) and message.strip():
                # the user's own words (e.g. plan feedback); capped, and never an approval
                # (a lone surrogate, e.g. from a pair cut in two by the phone, would make the event log's write fail)
                feedback = message.strip()[:MESSAGE_MAX].encode("utf-8", "replace").decode("utf-8")
                reply["message"] = "The user rejected this from their phone: " + feedback
            p["_message"] = feedback
            p["status"], p["decision"], p["_reply"] = "deciding", decision, reply
            p["_ev"].set()
        self.publish(p["session"])
        return 200, "sent to Claude"

    def choose_plan(self, pid, choice):
        """Approve a plan from the phone: press the number of the option, found on the screen, in the terminal dialog
        that is open while the ExitPlanMode hook waits, then close the request (no opinion; the dialog was answered).
        Presses nothing unless the dialog is on screen with exactly one option saying what was chosen."""
        if not isinstance(choice, str) or choice not in PLAN_CHOICES:   # (a JSON list/object would be unhashable)
            return 400, "choice must be " + " or ".join(PLAN_CHOICES)
        def check():   # the request, or the error; called with the lock held
            p = self.perms.get(pid)
            if not p:
                return None, (404, "unknown permission request")
            if p["tool_name"] != PLAN_TOOL:
                return None, (400, "not a plan")
            if p["status"] != "pending" or (p["expires"] is not None and core.now() > p["expires"]):
                return None, (409, f"already {p['status']}" if p["status"] != "pending" else "expired")
            return p, None
        with self.lock:
            p, err = check()
            if err:
                return err
            name = p["session"]
            if p.get("sdk"):   # no dialog: the answer is the mode claude goes on in (see SDK_PLAN_MODES)
                self._record(name, "PlanChoice", {"id": pid, "choice": choice})   # first: a failure must not strand a "deciding" card
                p["_message"] = None
                p["status"], p["decision"] = "deciding", "allow"
                p["_reply"] = {"decision": "allow", "updated_permissions": [
                    {"type": "setMode", "mode": SDK_PLAN_MODES[choice], "destination": "session"}]}
                p["_ev"].set()
                sdk = True
            else:
                sdk = False
        if sdk:
            self.publish(name)
            return 200, "sent to Claude"
        try:   # a first read outside the lock refuses early: tmux may be slow, and the lock is every session's
            key = plan_option(self.screen(name), choice)
        except Exception as e:
            return 409, str(e)
        if not key:
            return 409, ("Claude's plan question isn't on the terminal screen with exactly one option for that choice: "
                         "answer it in the terminal")
        with self.lock:  # held across the key press, so the request can't be decided in between
            p, err = check()
            if err:
                return err
            try:   # read again right before pressing: the first read may be seconds old (it waited for the lock), and
                # a digit pressed after the dialog was answered in the terminal would land in whatever is on screen now
                if plan_option(self.screen(name), choice) != key:
                    return 409, "the terminal changed while sending: answer it in the terminal"
                self.key(name, key)
            except Exception as e:
                return 409, str(e)
            self._record(name, "PlanChoice", {"id": pid, "choice": choice})
        # The press is only believed once the dialog is gone: Claude Code's dialogs drop keys for a moment after they
        # open. Looked at outside the lock (tmux calls); the request stays pending (and answerable) until then.
        # Two reads in a row without the dialog: one capture can be a redraw in between, and a single "gone" would then
        # be taken for an approval (the screen is all we have to go on, so it has to hold still).
        deadline, gone = time.monotonic() + PLAN_SETTLE, 0
        while gone < PLAN_GONE_READS and time.monotonic() < deadline:
            try:
                gone = gone + 1 if plan_option(self.screen(name), choice) is None else 0
            except Exception:
                gone = 0
            if gone < PLAN_GONE_READS:
                time.sleep(0.2)
        if gone < PLAN_GONE_READS:
            return 409, "the terminal didn't take it: tap again, or answer it in the terminal"
        with self.lock:
            p, err = check()
            if not err:
                # Claude Code doesn't end the hook for an approved plan (verified 2.1.325), so end the request here:
                # no opinion to Claude, which has already moved on, and the card goes away.
                p["decision"], p["status"], p["_note"] = None, "expiring", f"plan approved from the phone ({choice})"
                p["_ev"].set()
                # the dialog was seen to go away after our key, so Claude is executing: not "unknown" until its next hook
                if self._session(name)["state"] == "needs_input" and not self._pending(name):
                    self._set(name, "working", "plan approved")
                    self._save_state()
        self.publish(name)
        return 200, "sent to the terminal"

    def _finish_perm(self, p, status, note):
        """Final state of a request; called with the lock held."""
        p["status"] = status
        self._record(p["session"], "PermissionResult", {"id": p["id"], "status": status, "kind": p.get("kind"),
                                                    "decision": p["decision"], "answers": p.get("answers"),
                                                    "auto": bool(p.get("_auto")), "note": note,
                                                    "message": p.get("_message")})
        s = self._session(p["session"])
        if s["state"] == "needs_input" and not self._pending(p["session"]):
            if status == "delivered":
                self._set(p["session"], "working", f"{p['decision']}: {p['tool_name']}")
            elif p.get("sdk") and status in ("expired", "failed"):
                # claude withdrew the request (an interrupt; "failed" is an answer tapped in that instant, which found
                # the connection closed): it isn't blocked on it any more and its turn ends with a result frame
                # (store.turn_ended), which only a working session takes
                self._set(p["session"], "working", note)
            elif status == "timeout":
                self._set(p["session"], "needs_input", f"permission for {p['tool_name']} now in terminal")
            else:
                self._set(p["session"], "unknown", note)
        self._save_state()

    def _expire_plans(self, name, payload):
        """A pending plan request is stale once the main agent has gone past it: Claude Code doesn't end the hook when
        the plan dialog is approved in the terminal (verified 2.1.325; an Esc/No does end it), so the phone's card
        would stay until the timeout, then be "declined". No opinion to Claude, which has already moved on. Called with
        the lock held, for the main agent's events only (a background subagent's say nothing about the dialog)."""
        if payload.get("agent_id") or (self.sessions.get(name) or {}).get("kind") == "sdk":
            return   # (an SDK session's claude stays blocked on its request, whatever else fires; withdrawal ends it)
        for p in self._pending(name):
            if p["tool_name"] == PLAN_TOOL:
                p["decision"], p["status"], p["_note"] = None, "expiring", "plan answered in the terminal (Claude moved on)"
                p["_ev"].set()

    def _expire_perms(self, name, note, main_only=False):
        for p in self._pending(name):
            if main_only and p.get("_agent"):
                continue   # (an SDK session's turn or interrupt doesn't end a background agent's request: claude still waits)
            p["decision"] = None
            p["status"] = "expiring"
            p["_note"] = note
            p["_ev"].set()

    def _timeout_fallback(self, p):
        """The phone didn't decide in time. Call with the lock held, only while still pending.

        Default ("park"): auto-decline with a message, so Claude's turn ends and the session returns to idle
        -- a phone-only user is never stranded on a terminal dialog they can't reach. "terminal": give no
        opinion, so Claude's own terminal dialog takes over (for users who sit at one). A decline never
        approves anything, so the "nothing approved without a decision" invariant holds either way."""
        if core.PERMISSION_TIMEOUT_FALLBACK == "terminal":
            p["status"], p["_note"] = "expiring", "timed out; falling back to terminal dialog"
            return
        p["status"], p["decision"], p["_auto"] = "deciding", "deny", True
        p["_reply"] = {"decision": "deny", "message": AWAY_DECLINE}
        p["_note"] = "timed out; auto-declined (user away on phone)"

    def wait_permission(self, p, conn):
        """Block the hook's socket until decided, timed out, or the hook goes away. Returns the reply.

        On timeout the fallback is `_timeout_fallback` (park by default). The hook going away -- answered in
        the terminal, or Claude moved on -- is always "no opinion"; only a real timeout parks."""
        while not p["_ev"].wait(0.5):
            if p["expires"] is not None and core.now() > p["expires"]:
                with self.lock:
                    if p["status"] == "pending":
                        self._timeout_fallback(p)
                break
            r, _, _ = select.select([conn], [], [], 0)
            if r:
                try:
                    gone = conn.recv(1, 0x40) == b""  # MSG_DONTWAIT
                except BlockingIOError:
                    gone = False
                except OSError:
                    gone = True
                if gone:
                    with self.lock:
                        if p["status"] == "pending":
                            p["status"] = "expiring"
                            p["_note"] = "Claude withdrew the request" if p.get("sdk") else \
                                "hook went away (answered in terminal or Claude moved on)"
                    break
        with self.lock:
            if p["status"] == "deciding":
                return p["_reply"]
            return {"decision": None}

    def complete_permission(self, p, delivered, error=None):
        with self.lock:
            if p["status"] == "deciding":
                if delivered:
                    self._finish_perm(p, "delivered", p.get("_note") or f"{p['decision']} delivered to Claude")
                else:
                    self._finish_perm(p, "failed", f"could not deliver decision: {error}")
            else:
                note = p.get("_note", "expired")
                self._finish_perm(p, "timeout" if "timed out" in note else "expired", note)
        self.publish(p["session"])
        self.try_deliver(p["session"])

    def permissions(self):
        with self.lock:
            return [_public(p) for p in self.perms.values() if p["status"] in ("pending", "deciding")]
