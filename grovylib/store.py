"""The daemon's state: sessions, events, history. Store is assembled from the feature classes below."""
import hashlib
import json
import math
import os
import threading
from collections import deque

from . import core, manage, perms, projects, sdkrun, sessions, states, tasks, tmuxctl
from .tasks import Tasks
from .perms import Permissions
from .prompts import Prompts
from .manage import SessionLifecycle
from .pages import Pages
from .live import LiveCards
from .uploads import Attachments
from .issues import Issues
from .newproject import NewProjects
from . import steps
from .steps import Steps
from .sdkset import SdkSettings
from . import sidequery
from .sidequery import SideQueries


HISTORY = 600            # events kept in memory per session (a turn's steps count too)

TURN_TOOLS = 100   # tool calls listed per turn ("Worked for …"); beyond that only counted

DUP_WINDOW = 1.0  # seconds

# Fields of each hook payload worth keeping. Tool outputs are deliberately not stored.
KEEP = {
    "SessionStart": ("source", "model"),
    "SessionEnd": ("reason",),
    "UserPromptSubmit": ("prompt",),
    "PermissionRequest": ("tool_name", "tool_input"),
    "Notification": ("message", "title", "notification_type"),
    "Stop": ("last_assistant_message",),
    "StopFailure": ("error", "error_details", "last_assistant_message"),
}


session_order = states.session_order   # moved to states.py so the trunk-only daemon needn't import this module


def _last(events, limit):
    """The last `limit` events, not counting steps: a long turn's steps don't push the conversation out of view."""
    out, n = [], 0
    for r in reversed(events):
        if n >= limit:
            break
        out.append(r)
        n += r.get("type") != "Step"
    return out[::-1]


def _owner(r):
    """Session name of a stored record; records written before the rename used the key "ccs"."""
    return r.get("session", r.get("ccs"))


def _forgotten(r):
    """The names a `Forgot` record covers: what the removed session's records were logged under (manage._tombstone)."""
    names = r["data"].get("names") if isinstance(r.get("data"), dict) else None
    return {n for n in names if isinstance(n, str)} if isinstance(names, list) else {_owner(r)}


def _forgot_marks(path):
    """name -> id of the last `Forgot` record covering it in the event log: whatever was logged under that name
    before it belonged to a session that has since been removed."""
    marks = {}
    try:
        with open(path, "rb") as f:
            for line in f:
                if b'"Forgot"' in line:   # (cheap test first: the log can be large)
                    try:
                        r = json.loads(line)
                        if r.get("type") == "Forgot":
                            for n in _forgotten(r):
                                marks[n] = max(marks.get(n, 0), int(r["id"]))
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
    except OSError:
        pass
    return marks


class Store(Tasks, Permissions, Prompts, SessionLifecycle, Pages, LiveCards, Attachments, Issues, NewProjects,
            Steps, SideQueries, SdkSettings):
    def __init__(self, sdir, tmux_live=tmuxctl.tmux_managed, paste=None, notifier=None,
                 key=None, screen=tmuxctl.screen, lifecycle=None, oom=None, side_run=sidequery.run, unsend=None,
                 resubmit=tmuxctl.resubmit):
        self.dir = sdir
        self.lock = threading.RLock()
        self.tmux_live = tmux_live
        self.paste = paste or self._paste_by_kind   # (name, text, command, abort=): type into the TUI, or hand to the runner
        self.resubmit = resubmit   # presses Enter again on a prompt Claude Code dropped (Prompts._watch_submit; TUI only)
        self.key = key or self._key_by_kind         # (name, key)
        self.unsend = unsend or self._unsend_by_kind   # (name, uuid) -> the runner's {cancelled, state}
        self.withdrawing = set()   # ids of delivered prompts being withdrawn right now (cancel_prompt)
        self.screen = screen    # name -> the visible pane (to check a dialog before answering it)
        self.lifecycle = lifecycle or manage.Lifecycle()
        self.notifier = notifier
        self.oom = oom          # OomGuard or None (tests, systems without systemd)
        self._oom_tries = {}       # (session, pid) -> failed shielding passes so far (manage.OOM_TRIES)
        self.sessions = {}      # name -> runtime dict
        self.events = {}        # name -> deque of event records
        self._full = {}         # name -> {tool_use id: (a running call's whole input, its cut length)}: memory only (steps.py)
        self.perms = {}         # id -> permission dict (includes threading.Event under "_ev")
        self.prompts = []       # list of prompt dicts, persisted
        self.side_run = side_run   # how a side question is answered (sidequery.run; a fake in tests)
        self.sidequeries = []   # side questions {id, session, question, status, answer, error, ...}: in memory only
        self.seen = {}  # payload digest -> time; only a re-delivery within DUP_WINDOW is a duplicate
        self.subscribers = set()
        self.seq = 0
        self.log_path = os.path.join(sdir, "events.jsonl")
        self.state_path = os.path.join(sdir, "state.json")
        self.prompts_path = os.path.join(sdir, "prompts.json")
        self.pages_dir = os.path.join(sdir, "pages")
        self.pages_path = os.path.join(sdir, "pages.json")
        self.pages = {}         # id -> {id, session, name, title, version, updated, size}
        self.live = {}          # name -> {key -> {"rec": event record, "logged": time, "dirty": bool}}
        self.live_new = {}      # name -> deque of creation times (rate limit)
        self._pub_at, self._pub_timer = {}, {}
        self.plugins = None     # plugins.Plugins once grovyd has loaded the user's plugins
        self.peers = None       # peers.Peers in grovyd: other machines' sessions (empty without peers.json)
        self.issues_path = os.path.join(sdir, "issues.json")
        self.issues = {}        # session name -> {root, base, branch, worktree, created} (issues.py)
        self.issue_lock = threading.Lock()
        self.fresh = {}         # project folder new_project made -> kind, until its first session (newproject.py)
        self.project_lock = threading.Lock()
        self._load()

    # ------------------------------------------------------------ persistence
    def _load(self):
        self.aliases = self._read_aliases()
        pages = core.read_json(self.pages_path, {})
        self.pages = {k: v for k, v in pages.items() if core.ID_RE.match(k) and isinstance(v, dict)} \
            if isinstance(pages, dict) else {}
        issues = core.read_json(self.issues_path, {})
        self.issues = {k: v for k, v in issues.items() if core.valid_name(k) and isinstance(v, dict)} \
            if isinstance(issues, dict) else {}
        st = core.read_json(self.state_path, {})
        for name, s in (st.get("sessions") or {}).items():
            if core.valid_name(name) and isinstance(s, dict):
                self.sessions[name] = s
                s["injecting"] = None   # no prompt can be mid-delivery right after a restart (the paste thread is gone)
                if s.get("state") == "needs_input":
                    # The waiting hook saw EOF and exited without output, so Claude is now showing its
                    # terminal dialog: still needs_input (and therefore never typed into).
                    s["activity"] = "waiting in terminal (daemon restarted during a dialog)"
        self.prompts = [p for p in core.read_json(self.prompts_path, []) if isinstance(p, dict) and "id" in p]
        for p in self.prompts:
            if "session" not in p and "ccs" in p:  # pre-rename record
                p["session"] = p.pop("ccs")
        for p in self.prompts:
            p["force"] = False  # a confirmation never outlives the moment it was given
            if p.get("status") == "injected":  # crashed between typing and confirmation: never re-send
                p["status"], p["error"] = "unconfirmed", "daemon restarted before confirmation"
        forgot = _forgot_marks(self.log_path)
        runs = {}   # session -> the Step records of its turn so far, oldest first (at most TURN_STEPS)
        try:
            with open(self.log_path, "rb") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                        if "session" not in rec and "ccs" in rec:  # pre-rename record
                            rec["session"] = rec.pop("ccs")
                        raw = rec["session"]
                        rec["session"] = self._canon(raw)  # recorded under a name since renamed
                        self.seq = max(self.seq, int(rec["id"]))
                        if rec.get("type") == "Forgot" or forgot.get(raw, 0) > int(rec["id"]):
                            continue   # a removed session's: a later one with this name (or one renamed to it) starts blank
                        q = self.events.setdefault(rec["session"], deque(maxlen=HISTORY))
                        if rec.get("type") == "Live":   # a live widget is re-logged under its id on each update
                            key = (rec.get("data") or {}).get("key")
                            old = self.live.get(rec["session"], {}).get(key)
                            if old and old["rec"]["id"] == rec["id"]:
                                at = next((i for i, r in enumerate(q) if r is old["rec"]), None)
                                if at is not None:
                                    q[at] = old["rec"] = rec
                                continue   # (an update of a card that has scrolled out of memory is dropped)
                            self.live.setdefault(rec["session"], {})[key] = {"rec": rec, "logged": 0, "dirty": False}
                        if rec.get("type") == "Step":   # a turn's older steps leave before they can push the conversation out of `q`
                            run = runs.setdefault(rec["session"], deque())   # (steps.window, below, only trims what is left)
                            run.append(rec)
                            if len(run) > steps.TURN_STEPS:
                                gone = run.popleft()
                                try:
                                    q.remove(gone)
                                except ValueError:   # already out of memory
                                    pass
                        elif steps.turn_end(rec):
                            runs.pop(rec["session"], None)
                        q.append(rec)
                    except (ValueError, KeyError, TypeError):
                        continue  # truncated / corrupt record: skip it
            with open(self.log_path, "rb+") as f:  # make sure a torn last line can't swallow the next record
                f.seek(0, 2)
                if f.tell():
                    f.seek(-1, 2)
                    if f.read(1) != b"\n":
                        f.write(b"\n")
        except FileNotFoundError:
            pass
        for q in self.events.values():   # (a long turn's older steps are in the log, but not in the views)
            steps.trim(q)
        try:  # rotate only after reading, so ids keep counting up and recent history stays in memory
            if os.path.getsize(self.log_path) > 50 * 1024 * 1024:
                os.replace(self.log_path, self.log_path + ".1")
        except OSError:
            pass
        # Prompts left "unconfirmed" by an older matcher: confirm them if Claude did receive them.
        seen = {core.squash(r["data"].get("prompt", "")) for q in self.events.values() for r in q
                if r.get("type") == "UserPromptSubmit" and isinstance(r.get("data"), dict)}
        for p in self.prompts:
            if p.get("status") == "unconfirmed" and core.squash(p.get("text", "")) in seen:
                p["status"] = "submitted"
        self._log = open(self.log_path, "a", buffering=1)
        os.chmod(self.log_path, 0o600)

    def _save_state(self):
        core.atomic_write_json(self.state_path, {"sessions": self.sessions})

    def _save_pages(self):
        core.atomic_write_json(self.pages_path, self.pages)

    def _save_prompts(self):
        keep, count = [], {}
        for p in reversed(self.prompts):  # keep all pending + the last 50 per session
            count[p["session"]] = count.get(p["session"], 0) + 1
            if p["status"] in ("queued", "injected") or count[p["session"]] <= 50:
                keep.append(p)
        self.prompts = keep[::-1]
        core.atomic_write_json(self.prompts_path, self.prompts)

    # ------------------------------------------------------------ helpers
    def _is_sdk(self, name):
        with self.lock:
            return (self.sessions.get(name) or {}).get("kind") == "sdk"

    def _unsend_by_kind(self, name, mid):
        return sdkrun.command(name, {"op": "unsend", "uuid": mid})

    def _paste_by_kind(self, name, text, command=False, abort=None, mid=None):
        """Deliver a prompt: typed into the TUI's pane, or, for an SDK session, written whole as one message by its
        runner (no typing, no length limit). `abort()` is asked once before the write: nothing is typed in between."""
        if not self._is_sdk(name):
            return tmuxctl.paste_prompt(name, text, command, abort=abort)
        why = abort() if abort else None
        if why:
            raise tmuxctl.PasteAborted(why)
        sdkrun.command(name, {"op": "prompt", "text": text, **({"uuid": mid} if mid else {})})

    def _key_by_kind(self, name, key):
        if not self._is_sdk(name):
            return tmuxctl.send_key(name, key)
        if key != "Escape":
            raise RuntimeError(f"an SDK session has no terminal to press {key} in")
        sdkrun.command(name, {"op": "interrupt"})   # Escape is the user's "stop"

    @staticmethod
    def _read_aliases():
        return {a: n for n, v in sessions.registry().items() for a in (v.get("aliases") or [])}

    def _canon(self, name):
        """A renamed session's running Claude still reports its old name until it restarts."""
        return self.aliases.get(name, name)

    def _session(self, name):
        s = self.sessions.get(name)
        if s is None:
            s = self.sessions[name] = {"name": name, "kind": "tui", "state": "starting", "cwd": None,
                                       "claude_session_id": None, "last_event": None, "activity": "",
                                       "last_error": None, "background": 0, "injecting": None}
        return s

    def _record(self, name, etype, data, sid=None):
        self.seq += 1
        rec = {"id": self.seq, "ts": core.now(), "session": name, "claude_session_id": sid, "type": etype, "data": data}
        self._log.write(core.json_text(rec) + "\n")   # (tolerates a lone surrogate in claude's tool input)
        self.events.setdefault(name, deque(maxlen=HISTORY)).append(rec)
        if self.plugins:
            self.plugins.emit("event", name, rec)
        return rec

    def _set(self, name, state, activity=None):
        s = self._session(name)
        old, s["state"] = s.get("state"), state
        if self.plugins and old != state:
            self.plugins.emit("state", name, old, state)
        if activity is not None:
            s["activity"] = activity[:200]
        s["injecting"] = None   # a state change means this is no longer the prompt-delivery we set; try_deliver re-sets it
        s["last_event"] = core.now()

    def publish(self, name=None):
        msg = json.dumps({"session": name, "ts": core.now()})
        for q in list(self.subscribers):
            q.append(msg)
            q.wake.set()

    def _notify(self, name, kind, text):
        # A hub following this daemon (grovylib/peers.py) asked for these on its event stream (?notify=1).
        # Decided per event: with a hub attached the hub pushes (the phone subscribes there), so this daemon skips only
        # the built-in push; its own GROVY_NOTIFY_CMD (explicit per-machine config) and other plugins' notify callbacks
        # still run (the same command on both machines notifies twice); with none attached (link down) all run, as unfollowed.
        # Only this daemon's own sessions: a follower drops a peer's "pc:NAME" (core.valid_name), so a hub that is itself
        # followed (a gateway in front of a trunk with grafts) still tells its grafts' events itself.
        msg = None
        for q in (list(self.subscribers) if ":" not in name else []):
            if getattr(q, "notify", False):
                msg = msg or json.dumps({"notify": {"session": name, "kind": kind, "text": str(text)[:300]}})
                q.append(msg)
                q.wake.set()
        if self.notifier:
            self.notifier.send(name, kind, text)
        if self.plugins:
            self.plugins.emit("notify", name, kind, text, skip=("push",) if msg else ())

    # ------------------------------------------------------------ hook ingestion
    def ingest(self, name, payload):
        """Apply one non-blocking hook event. Returns False if it was a duplicate."""
        name = self._canon(name)
        ev = payload.get("hook_event_name")
        sid = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
        digest = hashlib.sha256(json.dumps([name, payload], sort_keys=True).encode()).hexdigest()
        if ev in ("PostToolUse", "Stop", "StopFailure") and not payload.get("agent_id"):
            self.read_steps(name)   # what Claude wrote up to here comes before this event
        with self.lock:
            t = core.now()
            # Hook payloads carry no unique id, so identical content can be a genuine repeat
            # ("continue" typed twice, the same idle notification). Only a near-instant re-delivery
            # of the same payload is treated as a duplicate.
            if t - self.seen.get(digest, -1e9) < DUP_WINDOW:
                return False
            self.seen[digest] = t
            if len(self.seen) > 1000:
                self.seen = {k: v for k, v in self.seen.items() if t - v < DUP_WINDOW}
            s = self._session(name)
            if ev in tasks.TASK_EVENTS or (ev == "PostToolUse" and payload.get("agent_id")):
                # Fired inside a subagent, or about one: it updates the list of background work and nothing else.
                # A subagent's tool calls aren't the session's state (they can even arrive after the parent's Stop).
                self._track_tasks(s, ev, payload, t)
                if ev != "PostToolUse":   # a subagent's every tool call isn't worth a state write
                    self._save_state()
            else:
                self._apply(name, s, ev, payload, sid, t)
                self._save_state()
        self.publish(name)
        self.try_deliver(name)
        return True

    def _apply(self, name, s, ev, payload, sid, t):
        """One hook event of the session itself (not of a subagent), under the lock."""
        if payload.get("cwd"):
            s["cwd"] = str(payload["cwd"])
        tp = payload.get("transcript_path")   # the live conversation file; kept so a side question can read it
        if isinstance(tp, str) and os.path.isabs(tp):   # between turns, after s["tx"] is gone (steps.py)
            s["transcript"] = tp
        self._steps_follow(s, payload)
        if ev in perms.PLAN_MOVED_ON:
            self._expire_plans(name, payload)
        if ev != "PostToolUse":
            data = {k: core.clip(payload[k]) for k in KEEP.get(ev, ()) if k in payload}
            if ev in ("Stop", "StopFailure"):
                self._steps_end(s, data)   # (read up to here just before, in ingest)
            if ev == "Stop":
                data["background_tasks"] = tasks._count(payload.get("background_tasks"))
                names = [x["description"] or x["type"] for x in self._task_snapshot(s, payload.get("background_tasks"), t)]
                if names:
                    data["background_names"] = names[:10]
                turn = s.pop("turn", None)
                if turn:   # "Worked for …": how long the turn took and what it ran
                    data["worked"] = round(t - turn["start"], 1)
                    data["tools"], data["tool_count"] = turn["tools"], turn["count"]
            if ev == "UserPromptSubmit":
                p = self._confirm_prompt(name, payload.get("prompt", ""))
                if p:
                    data["sent"] = p["created"]  # when the user sent it; the event's ts is when Claude read it
            self._record(name, ev, data, sid)
        if ev == "SessionStart":
            s.pop("settled", None)
            s["claude_session_id"] = sid
            s["last_error"] = None
            src = payload.get("source")
            if src in ("startup", "clear"):
                s["goal"] = None   # a fresh conversation, or /clear (even typed in the terminal), has no goal
            ours = False
            for p in self.prompts:  # /clear and /compact emit no UserPromptSubmit; this is their receipt
                if p["session"] == name and p["status"] == "injected" and p.get("command") == src \
                        and core.now() - p["updated"] < states.COMMAND_TIMEOUT:  # a stale one must not turn auto-compaction into "idle"
                    p["status"], p["updated"], ours = "submitted", core.now(), True
                    self._save_prompts()
            if src in ("startup", "resume"):
                self._task_snapshot(s, [], t)   # a new Claude process: whatever the old one ran is gone
                self._steps_end(s)
            if src == "compact" and not ours and s["state"] == "working":
                s["last_event"] = core.now()  # automatic compaction mid-turn: Claude is still working
                s["injecting"] = None   # ...but the context just changed under any in-flight delivery: this path
                #                         skips _set (which is what clears it elsewhere), so clear it here too, or
                #                         _still_safe keeps typing/pressing Enter into a compacting turn.
            else:
                self._set(name, "idle", f"session {src or 'start'}")
        elif ev == "UserPromptSubmit":
            text = core.norm(payload.get("prompt", ""))
            m = tasks.MACHINE_PROMPT.match(text)  # injected by Claude Code itself, not typed by the user
            self._steps_begin(s, payload)   # (before the state changes: it tells a new turn from one going on)
            if not m:
                s.pop("settled", None)
            self._set(name, "working", tasks.MACHINE_LABEL[m.group(1)] if m else "prompt: " + text[:120])
            done = tasks.MACHINE_TASK.match(text)
            if done:   # that task has finished (Claude Code's next list will agree)
                self._drop_task(s, done.group(1) or done.group(2))
            s["turn"] = {"start": t, "tools": [], "count": 0}
        elif ev == "PostToolUse":
            self._task_launched(s, payload, t)
            turn = s.get("turn")
            if turn is not None:
                turn["count"] += 1
                if len(turn["tools"]) < TURN_TOOLS:
                    turn["tools"].append(core.tool_summary(payload.get("tool_name"), payload.get("tool_input")))
            if s["state"] != "exited" and not self._pending(name):
                self._set(name, "working", f"ran {payload.get('tool_name', 'tool')}")
        elif ev == "Stop":
            msg = core.norm(payload.get("last_assistant_message") or "")
            # With background tasks Claude still accepts input, so "idle" stays truthful; the UI shows the tasks.
            self._set(name, "idle", msg[:200] or "turn finished")
            s["settled"] = [s["state"], s["activity"]]   # how the last turn ended: shown again by turn_ended
            bg = f" ({s['background']} still running)" if s.get("background") else ""
            self._notify(name, "done", "finished: " + (msg[:80] or "turn complete") + bg)
        elif ev == "StopFailure":
            err = str(payload.get("error") or "error")
            s["last_error"] = err
            self._set(name, "error", f"failed: {err}")
            s["settled"] = [s["state"], s["activity"]]
            self._notify(name, "error", f"error: {err}")
        elif ev == "Notification":
            nt = payload.get("notification_type")
            if nt == "permission_prompt" and not self._pending(name):
                # A terminal dialog we have no hook for (or a hook that gave up): only the terminal can answer.
                self._set(name, "needs_input", "waiting in terminal: " + str(payload.get("message", ""))[:120])
                self._notify(name, "input", "needs attention in terminal")
            elif nt in ("elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"):
                self._set(name, "needs_input", str(payload.get("message", ""))[:160])
                self._notify(name, "input", "needs input in terminal")
            elif nt == "idle_prompt" and s["state"] not in ("needs_input",):
                self._set(name, "idle")
            else:
                s["last_event"] = core.now()
        elif ev == "SessionEnd":
            if payload.get("reason") in ("clear", "resume"):
                s["last_event"] = core.now()  # same process continues with a new conversation (SessionStart)
            else:
                self._expire_perms(name, "Claude session ended")
                self._set(name, "exited", f"conversation ended ({payload.get('reason', '')})")
                s["goal"] = s["transcript"] = None
                self._task_snapshot(s, [], t)
                self._steps_end(s)
                self._fail_queued(name, "Claude exited before it was sent")

    def turn_ended(self, name, d):
        """An SDK session's runner saw a turn's result frame that no Stop hook accompanied: the turn was interrupted
        (from the phone), or it was a built-in command like /context, which runs without a model and fires no hook.
        Or Claude filed a notification without a turn: once the usage limit has stopped it, each further agent that
        fails on the limit fires UserPromptSubmit and is only noted. The session then shows how its last turn ended
        (the error), not that something finished.
        The result frame confirms Claude is idle again (unlike Esc in the TUI, which emits nothing, so the session is
        left "unknown" there). Only a working session changes: a result after a Stop is never sent (sdkrun.py)."""
        name = self._canon(name)
        with self.lock:
            s = self.sessions.get(name)
            if not s or s.get("kind") != "sdk":
                return
            reason = d.get("reason")
            noted = d.get("origin") == "task-notification"   # Claude's own turn: never the receipt of a prompt
            waiting = any(p["session"] == name and p["status"] == "injected" for p in self.prompts)
            if noted and waiting:   # a prompt was handed over meanwhile: Claude reads it next, and its end will follow
                return
            # (idle or error with a command handed over: a notification's turn ended first, this is the command's end)
            if s["state"] not in ("working", "needs_input") and not (
                    waiting and reason == "command" and s["state"] in states.INPUT_STATES):
                return
            self._expire_perms(name, "the turn ended", main_only=True)   # a request still open belonged to it (control_cancel_request)
            sent = None
            for p in self.prompts:   # a command's only receipt (no UserPromptSubmit)
                if p["session"] == name and p["status"] == "injected":
                    p["status"], p["updated"], sent = "submitted", core.now(), p
            text = d.get("result")
            if reason == "command" and isinstance(text, str) and text.strip():   # a local command's output: the reply
                self._record(name, "CommandResult", {"prompt": core.clip(sent["text"], 500) if sent else None,
                                                     "text": core.clip(text, 4000), "error": d.get("is_error") is True},
                             d.get("session_id") if isinstance(d.get("session_id"), str) else None)
            self._drop_foreground_subagents(s)
            if noted and s.get("settled") and reason == "command" and not text and not d.get("is_error"):
                s.pop("turn", None)   # ("command": no model turn was run)
                self._steps_end(s)
                self._set(name, *s["settled"])
            else:
                self._set(name, "idle", "interrupted" if reason == "interrupted" else
                          "command finished" if reason == "command" else "turn ended")
                s["settled"] = [s["state"], s["activity"]]
            self._save_state()
            self._save_prompts()
        self.publish(name)
        self.try_deliver(name)

    def status(self, name, d):
        """Status-line data (model, effort, context). Claude refreshes it often: keep it in memory and
        only notify browsers when something visible changed."""
        def num(v):   # finite: json.loads accepts NaN/Infinity, which int() refuses and the browser can't parse
            ok = isinstance(v, int) or (isinstance(v, float) and math.isfinite(v))
            return v if ok and not isinstance(v, bool) else None
        cw = d.get("context_window") if isinstance(d.get("context_window"), dict) else {}
        used = None
        if num(cw.get("remaining_percentage")) is not None:  # accounts for the compaction reserve
            used = 100 - int(cw["remaining_percentage"])
        elif num(cw.get("used_percentage")) is not None:
            used = int(cw["used_percentage"])
        cu = cw.get("current_usage") if isinstance(cw.get("current_usage"), dict) else {}
        parts = [p for p in (cu.get(k) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
                 if num(p) is not None]
        total = sum(parts)   # finite parts can still add up to inf (int() raises): bounded, like the window below
        tokens = int(total) if parts and 0 <= total < 1e15 else None
        size = cw.get("context_window_size")
        size = int(size) if num(size) and 0 < size < 1e15 else None
        model = d.get("model") if isinstance(d.get("model"), dict) else {}
        effort = d.get("effort") if isinstance(d.get("effort"), dict) else {}
        rl = d.get("rate_limits") if isinstance(d.get("rate_limits"), dict) else {}
        limits = {}
        for k, key in (("5h", "five_hour"), ("7d", "seven_day")):   # account-wide, not per session
            w = rl.get(key) if isinstance(rl.get(key), dict) else {}
            if num(w.get("used_percentage")) is not None:
                limits[k] = {"used": max(0, min(100, int(w["used_percentage"]))), "resets": num(w.get("resets_at"))}
        meta = {"limits": limits or None, "model": str(model.get("display_name") or model.get("id") or "")[:40] or None,
                "effort": str(effort.get("level") or "")[:20] or None,
                "fast": d.get("fast_mode") is True,
                "context": max(0, min(100, used)) if used is not None else None,
                # absolute size (tokens now / window), when Claude Code reports both
                "tokens": tokens if size and tokens is not None else None,
                "max": size if size and tokens is not None else None}
        with self.lock:
            name = self._canon(name)
            s = self.sessions.get(name)
            if s and s.get("kind") == "sdk":   # the TUI has no way to say it (and a meta of its own stays as it was)
                mode = d.get("permission_mode")
                meta["mode"] = mode[:20] if isinstance(mode, str) and mode else None
            if not s:
                return
            old = s.get("meta") or {}
            s["meta"] = meta
            # tokens/max change on nearly every API call: keep them fresh in memory, but only save and notify when
            # something else changed (they reach a browser with the next update, at most ~1% stale)
            if all(old.get(k) == meta[k] for k in meta if k not in ("tokens", "max")) and "context" in old:
                return
            self._save_state()
        self.publish(name)

    # ------------------------------------------------------------ history / search (from the log on disk)
    def history(self, name, before=None, q=None, limit=100):
        """Older events (id < before), or prompts/replies containing q (newest first)."""
        q = q.lower() if q else None
        out = []
        after, closed = 0, False   # steps of the turn that `before` cuts in two, which the page already has (see steps.window)
        try:
            with open(self.log_path, "rb") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(r, dict):
                        continue
                    if r.get("type") == "Forgot":   # what came before, under the removed session's names, was its own
                        gone = _forgotten(r)
                        out = [x for x in out if _owner(x) not in gone]
                        continue
                    if self._canon(_owner(r)) != name:
                        continue
                    if q:
                        d = r.get("data") or {}
                        text = d.get("prompt") or d.get("last_assistant_message") or ""
                        if r.get("type") in ("UserPromptSubmit", "Stop", "Steered") and q in str(text).lower():
                            out.append(r)
                    elif before is not None and r.get("id", 0) < before:
                        out.append(r)
                    elif before is not None and not closed:
                        if steps.turn_end(r):
                            closed = True
                        elif r.get("type") == "Step":
                            after += 1
        except OSError:
            return []
        latest = {r.get("id"): r for r in out}   # a live widget appears once per logged update: keep the last
        out = [r for r in out if latest.get(r.get("id")) is r]
        return out[::-1][:limit] if q else _last(steps.window(out, after=after), limit)

    # ------------------------------------------------------------ views
    def summary(self, name):
        s = dict(self.sessions[name])
        s.pop("settled", None)
        tx = s.pop("tx", None)   # where the transcript is read: the daemon's business; what it says of the turn:
        s["steps_more"] = (tx or {}).get("more", 0)   # earlier steps of this turn the page no longer has
        s["running"] = steps.running(tx) if tx and s.get("state") == "working" else []   # calls written, not answered
        s.pop("home", None)   # its Claude's configuration directory (accounts.py)
        s.pop("transcript", None)   # the conversation's path (for side questions): also the daemon's business
        s.pop("injecting", None)   # which prompt is being typed right now: internal to the delivery gate
        mine = [p for p in self.prompts if p["session"] == name]
        s["pending_permissions"] = len(self._pending(name))
        s["queued_prompts"] = sum(p["status"] in ("queued", "injected") for p in mine)
        s["accepts_input"] = s["state"] in states.INPUT_STATES and not s["pending_permissions"]
        issue = self.issues.get(name)
        s["issue"] = {"branch": issue["branch"], "base": issue["base"], "root": issue["root"],
                      "worktree": issue.get("worktree"), "tag": issue.get("tag")} if issue else None   # tag: a plugin's (a PR review), not Finish-able
        s["repo"] = projects.repo_of(s.get("cwd"), cached=True)   # which repo (and worktree) it works in: for grouping the list
        s["can_force"] = self._forceable(s) and not s["pending_permissions"]
        # background work, oldest first (none once Claude has exited, even if its end went unreported)
        s["tasks"] = [] if s["state"] == "exited" else sorted(
            (dict(x) for x in (s.get("tasks") or {}).values()), key=lambda x: x.get("since") or 0)
        return s

    _warmer = None
    WARM_WAIT = 0.5

    def _warm_repos(self):
        """Read each session's repo from disk, outside the lock: summary() only uses what this has cached. On a worker
        thread, waited for at most WARM_WAIT: a folder on a hung mount leaves that one thread stuck (no second one is
        started meanwhile) and the list answers with what is cached, instead of hanging every request."""
        with self.lock:
            cwds = [s.get("cwd") for s in self.sessions.values()]
            t = self._warmer
            if t is None or not t.is_alive():
                t = self._warmer = threading.Thread(target=projects.refresh_repos, args=(cwds,), daemon=True,
                                                    name="grovy-repos")
                t.start()
        t.join(self.WARM_WAIT)

    def list_sessions(self, warm=True):
        if warm:   # a caller already holding the lock warms the cache itself, before taking it
            self._warm_repos()
        with self.lock:
            out = [self.summary(n) for n in self.sessions]
        out.sort(key=session_order)
        return out

    def detail(self, name, limit=100, warm=True):
        if warm:
            self._warm_repos()
        with self.lock:
            if name not in self.sessions:
                return None
            ses = self.summary(name)
            if ses["running"]:   # the whole input of what runs now: only here, not in the session list
                ses["running"] = steps.running(self.sessions[name].get("tx"), full=self._full.get(name))
            return {"session": ses, "now": core.now(),   # the page corrects for its own clock's offset
                    "events": _last(list(self.events.get(name, ())), limit),
                    "permissions": [perms._public(p) for p in self.perms.values()
                                    if p["session"] == name and p["status"] in ("pending", "deciding")],
                    "prompts": [p for p in self.prompts if p["session"] == name][-30:],
                    "side": self.side_for(name),
                    "pages": {k: {"version": p["version"], "title": p["title"], "share": p.get("share")}
                              for k, p in self.pages.items() if p["session"] == name}}
