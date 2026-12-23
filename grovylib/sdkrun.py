"""The SDK backend: `grovy sdk-run NAME` is what an SDK session's tmux pane runs instead of Claude Code's terminal UI.

It starts claude headless (`claude -p --input-format stream-json --output-format stream-json --permission-prompt-tool
stdio`) and drives it over the stream protocol the Agent SDK uses (we don't use the SDK package). What it does:
  * `initialize`, registering a callback for each hook event grovy uses; each `hook_callback` goes through
    `hook.handle`, the very code the TUI's `grovy hook` runs, and its output is the reply (steering, ...);
  * `can_use_tool` (a permission question) becomes a PermissionRequest through the same `hook.handle`, in a worker
    thread; the user's decision is the reply, and it waits as long as it takes;
  * SessionStart at startup/resume isn't delivered to callbacks by claude: it is synthesized here;
  * the status line (model, effort, context, limits) claude doesn't run headless is built from the stream;
  * the daemon's commands (a prompt, an interrupt, a control request) arrive on a Unix socket of the runner's own.
Everything sent to the daemon goes through an ordered outbox that retries until the daemon answers (it is down for a
second while it restarts). The wire protocol is documented in docs/DESIGN.md ("SDK sessions").
"""
import collections
import json
import os
import re
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import uuid

from . import claude, core, hook, projects, sessions


CONTROL_TIMEOUT = 30
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
HOOK_EVENTS = tuple(e for e in claude.HOOK_EVENTS if e != "PermissionRequest")   # that one comes as can_use_tool
EFFORT_SET = re.compile(r"Set effort level to (\w+)")   # what claude answers /effort X with
MODEL_KEYS = ("value", "resolvedModel", "displayName", "description", "supportsEffort", "supportedEffortLevels",
              "supportsFastMode", "supportsAutoMode")
MAX_FAILS = 20          # answers that aren't an ack before the outbox drops a message (it would block every later one)
STEER_WAIT = 3.0        # how long a PostToolUse waits for the daemon's answer (same as the TUI hook)


# ---------------------------------------------------------------- the daemon's side: talking to a runner

def command(name, msg, timeout=CONTROL_TIMEOUT + 5):
    """Send one command to session `name`'s runner and return its answer ({"ok": True, ...}). Raises RuntimeError."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(core.sdk_sock_path(name))
        s.sendall(json.dumps(msg).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        reply = json.loads(data) if data.strip() else None
    except (OSError, ValueError) as e:
        raise RuntimeError(f"the session's runner isn't answering: {e}")
    finally:
        s.close()
    if not isinstance(reply, dict) or reply.get("error") or not reply.get("ok"):
        raise RuntimeError((reply or {}).get("error") or "the session's runner gave no answer")
    return reply


def info(name):
    """What the runner knows of claude: commands, models, mode ... (from its memory: cheap). Raises RuntimeError."""
    return command(name, {"op": "info"}, timeout=5)


# ---------------------------------------------------------------- the runner's side

def claude_argv(name, extra_args, settings=None):
    """(argv, session id) of the headless claude of session `name`. `extra_args` are the session's own flags
    (--resume ID, --fork-session, --model, --permission-mode ...). The id is known up front: --session-id for a new
    conversation (and a fork), the --resume id otherwise. grovy's context (widget guide, the user's instructions) is the
    appended system prompt: claude doesn't deliver SessionStart at startup to the stream. An issue's note isn't (it may
    hold text a stranger wrote): see Runner.run_hook."""
    extra = list(extra_args)
    argv = [claude.claude_cmd(), "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--permission-prompt-tool", "stdio", "--settings", settings or claude.hook_settings(name, kind="sdk")]
    context = claude.session_context(name, issue=False)
    if context:
        argv += ["--append-system-prompt", context]
    argv += claude.model_args(extra) + extra
    _, resumed, rid = claude.split_resume(extra)
    if resumed and "--fork-session" not in extra:   # claude refuses --session-id here; `--continue` has no id we know
        return argv, rid
    if "--session-id" in extra and extra.index("--session-id") + 1 < len(extra):
        return argv, extra[extra.index("--session-id") + 1]
    sid = str(uuid.uuid4())
    return argv + ["--session-id", sid], sid


class NotApplied(OSError):
    """The daemon didn't confirm a message (connection closed with no answer)."""


class Outbox:
    """Everything for the daemon, in order, retried until it is delivered. `post` never waits; `ask` waits (up to its
    timeout) for the daemon's reply. If an `ask` gives up before its message is sent, the message still goes (the
    record matters) but without asking for steering, so no message is taken from the queue for nobody."""

    def __init__(self):
        self.q = collections.deque()
        self.cv = threading.Condition()
        self.closed = False
        self.thread = threading.Thread(target=self._run, name="grovy-outbox", daemon=True)
        self.thread.start()

    def post(self, msg):
        with self.cv:
            self.q.append({"msg": {**msg, "mid": uuid.uuid4().hex}})   # the daemon applies a mid once, however often it is resent
            self.cv.notify_all()

    def ask(self, msg, timeout):
        item = {"msg": {**msg, "mid": uuid.uuid4().hex}, "ev": threading.Event(), "reply": None, "abandoned": False}
        with self.cv:
            self.q.append(item)
            self.cv.notify_all()
        if not item["ev"].wait(timeout):
            with self.cv:
                if not item["ev"].is_set():
                    item["abandoned"] = True
                    raise OSError("the daemon didn't answer in time")
        return item["reply"]

    def flush(self, timeout):
        end = time.monotonic() + timeout
        with self.cv:
            while self.q and time.monotonic() < end:
                self.cv.wait(0.1)
            return not self.q

    def close(self):
        self.closed = True

    def _send(self, item):
        from . import client
        msg = item["msg"]
        if "ev" in item and not item["abandoned"]:
            reply = client.sock_request(msg, timeout=STEER_WAIT)
            if reply is None:   # EOF: the daemon may not have applied it
                raise NotApplied("the daemon didn't answer")
            with self.cv:
                if not item["abandoned"]:
                    item["reply"] = reply
                    item["ev"].set()
                    return
            # The reader gave up first, so any steering in this reply reached nobody: falling through sends the same
            # mid again without want_steer, and the daemon puts what that mid took back in the queue.
        if item.get("abandoned"):
            msg = {k: v for k, v in msg.items() if k != "want_steer"}
        # "ack": the daemon answers once it has applied the message, so the next one can't overtake it (each
        # connection is its own thread there). A closed connection with no answer is not an ack: it is sent again.
        reply = client.sock_request({**msg, "ack": True}, timeout=5.0)
        if reply != {"ok": True}:   # EOF (the daemon died, or failed on it): not applied, so not done
            raise NotApplied("the daemon didn't acknowledge it")

    def _run(self):
        delay = 0.1
        while not self.closed:
            with self.cv:
                while not self.q and not self.closed:
                    self.cv.wait(0.5)
                item = self.q[0] if self.q else None
            if item is None:
                continue
            try:
                self._send(item)
            except (OSError, ValueError) as e:
                if isinstance(e, NotApplied):   # the daemon answered, wrongly: a message it always fails on must not block the rest
                    item["fails"] = item.get("fails", 0) + 1
                    if item["fails"] >= MAX_FAILS:
                        print(f"grovy sdk-run: dropping a message the daemon never applied: {item['msg'].get('type')}",
                              file=sys.stderr, flush=True)
                        with self.cv:
                            self.q.popleft()
                            self.cv.notify_all()
                        continue
                time.sleep(delay)   # the daemon is restarting (or the reply was lost): same message again, same order
                delay = min(delay * 2, 1.0)
                continue
            delay = 0.1
            with self.cv:
                self.q.popleft()
                self.cv.notify_all()


class Runner:
    def __init__(self, name, extra_args):
        self.name = name
        self.extra = list(extra_args)
        self.cwd = os.getcwd()
        self.outbox = Outbox()
        self.proc = None
        self.wlock = threading.Lock()
        self.rid = 0
        self.pending = {}            # request_id -> {"ev", "resp"}: our control requests awaiting claude's answer
        self.perm_socks = {}         # claude's can_use_tool request_id -> the daemon connection waiting on the user
        self.cancelled = set()       # ... those claude withdrew (control_cancel_request)
        self.hookq = collections.deque()
        self.hook_cv = threading.Condition()
        self.closing = False
        self.sid = None
        self.transcript = None
        self.claude_state = None     # the last session_state_changed: running | idle | requires_action
        # Turn bookkeeping (see on_result): a result frame with no Stop before it ends the turn by itself.
        # Both are about one turn, and "running" doesn't mark each: claude stays "running" as long as a background agent
        # lives, whatever turns come and go. So a result clears `stopped`, and system/init (sent for each turn, local
        # commands included) clears `pending_start` as "running" does.
        self.stopped = False         # claude sent a Stop/StopFailure (or /clear, /compact finishing) this turn
        self.pending_start = False   # a prompt was written and claude hasn't said "running" for it yet
        self.cmd_turn = False        # that prompt was /clear or /compact: SessionStart ends it like a Stop
        self.note_due = False        # an issue's note is to go with the next UserPromptSubmit (after each SessionStart)
        # The status line:
        self.models = dict(claude.MODELS)   # resolved model id -> display name (then from initialize)
        self.model_id = None
        self.effort = None
        self.fast = False
        self.context = None          # percent used
        self.context_tokens = self.context_max = None   # absolute, from the same answer
        self.limits = {}
        self.mode = None             # the permission mode: default, acceptEdits, plan, auto ... (not shown by the TUI)
        self.fast_reason = None      # why fast mode can't serve (fast_mode_disabled_reason), None when nothing blocks it
        self.commands = []           # what claude lists as commands (skills included): [{name, description, hint}]
        self.model_list = []         # what claude offers for set_model, trimmed (see MODEL_KEYS)
        self.ctx_ev = threading.Event()
        self.ready = False           # claude answered `initialize` (commands and models are known)

    # ------------------------------------------------------------ claude's stdin/stdout
    def send(self, obj):
        data = json.dumps(obj) + "\n"   # ASCII: claude's stdin is strict UTF-8, which a lone surrogate would break
        with self.wlock:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    def request(self, req, timeout=CONTROL_TIMEOUT):
        """A control request to claude; its response, or RuntimeError."""
        with self.wlock:
            self.rid += 1
            rid = f"grovy-{self.rid}"
        slot = self.pending[rid] = {"ev": threading.Event(), "resp": None}
        try:
            self.send({"type": "control_request", "request_id": rid, "request": req})
            if not slot["ev"].wait(timeout):
                raise RuntimeError("claude didn't answer in time")
        except (OSError, ValueError) as e:
            raise RuntimeError(f"claude isn't accepting input: {e}")
        finally:
            self.pending.pop(rid, None)
        if slot["resp"] is None:   # woken by EOF (claude is gone), not by an answer: never a success
            raise RuntimeError("claude has exited")
        resp = slot["resp"]
        if resp.get("subtype") == "error":
            raise RuntimeError(str(resp.get("error") or "claude refused"))
        return resp.get("response") or {}

    def respond(self, rid, response=None, error=None):
        body = {"subtype": "error", "request_id": rid, "error": error} if error else \
            {"subtype": "success", "request_id": rid, "response": response if response is not None else {}}
        try:
            self.send({"type": "control_response", "response": body})
        except (OSError, ValueError):
            pass   # claude is gone (send() writes ASCII, so no UnicodeError)

    def reader(self):
        for line in self.proc.stdout:
            try:
                f = json.loads(line)
            except ValueError:
                continue
            if isinstance(f, dict):
                try:
                    self.frame(f)
                except Exception as e:   # one odd frame must not stop the stream
                    print(f"grovy sdk-run: frame {f.get('type')}/{f.get('subtype')}: {type(e).__name__}: {e}",
                          file=sys.stderr, flush=True)
        with self.hook_cv:   # EOF: wake everything that waits
            self.hook_cv.notify_all()
        for slot in list(self.pending.values()):
            slot["ev"].set()

    def frame(self, f):
        t, sub = f.get("type"), f.get("subtype")
        if t == "control_request":
            req = f.get("request") if isinstance(f.get("request"), dict) else {}
            rid = f.get("request_id")
            if req.get("subtype") == "hook_callback":
                self.note_stop(req.get("input"))
                with self.hook_cv:
                    self.hookq.append((rid, req))
                    self.hook_cv.notify_all()
            elif req.get("subtype") == "can_use_tool":
                threading.Thread(target=self.can_use_tool, args=(rid, req), daemon=True, name="grovy-perm").start()
            else:
                self.respond(rid, error=f"unsupported request {req.get('subtype')}")
        elif t == "control_response":
            resp = f.get("response") if isinstance(f.get("response"), dict) else {}
            slot = self.pending.get(resp.get("request_id"))
            if slot:
                slot["resp"] = resp
                slot["ev"].set()
        elif t == "control_cancel_request":   # claude no longer waits for that answer (interrupted): never answer it
            self.cancelled.add(f.get("request_id"))
            sock = self.perm_socks.get(f.get("request_id"))
            if sock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)   # the daemon sees EOF: "no longer asked"
                except OSError:
                    pass
        elif t == "system" and sub == "init":
            self.pending_start = False
            self.learn(f.get("session_id"))
            self.model_id = f.get("model") or self.model_id   # (/model X, a local command, sends one: the new model)
            if "fast_mode_state" in f:
                self.fast = f["fast_mode_state"] == "on"
                self.fast_reason = f.get("fast_mode_disabled_reason")
            self.mode = f.get("permissionMode") or self.mode
            self.push_status()
        elif t == "system" and sub == "status" and f.get("permissionMode"):   # a mode change, ours or claude's own
            if f["permissionMode"] != self.mode:
                self.mode = f["permissionMode"]
                self.push_status()
        elif t == "system" and sub == "commands_changed":   # /reload-plugins, a new skill on disk ...
            self.learn_commands(f.get("commands"))
        elif t == "system" and sub == "session_state_changed":
            self.claude_state = f.get("state")
            if f.get("state") == "running":
                self.pending_start = False
                self.stopped = False
        elif t == "rate_limit_event":
            self.rate_limits(f.get("rate_limit_info"))
        elif t == "result":
            self.on_result(f)

    def learn(self, sid, transcript=None):
        """The conversation's id (it changes on /clear) and where its transcript is."""
        if isinstance(sid, str) and sid:
            if sid != self.sid:
                self.sid, self.transcript = sid, None
            if not self.transcript:
                self.transcript = os.path.join(projects._project_dir(self.cwd), sid + ".jsonl")
        if isinstance(transcript, str) and os.path.isabs(transcript):
            self.transcript = transcript

    # ------------------------------------------------------------ the end of a turn
    def note_stop(self, payload):
        """Is this hook the end of the turn? Noted as the frame is read, not when the hook runs: claude's result may
        be read before that, and the mark would then be left for the next turn."""
        if not isinstance(payload, dict) or payload.get("agent_id"):
            return
        event, source = payload.get("hook_event_name"), payload.get("source")
        if event in ("Stop", "StopFailure") or (event == "SessionStart" and (
                source == "clear" or (source == "compact" and self.cmd_turn))):
            self.stopped = True
            if event == "SessionStart":
                self.cmd_turn = False   # its end: a later automatic compaction is not

    def on_result(self, f):
        self.learn(f.get("session_id"))
        self.ctx_ev.set()   # refresh the status line (context grew)
        if f.get("fast_mode_state"):
            self.fast = f["fast_mode_state"] == "on"
            self.fast_reason = f.get("fast_mode_disabled_reason")
        m = EFFORT_SET.match(f.get("result") or "") if f.get("num_turns") == 0 else None
        if m and m.group(1) != self.effort:   # /effort X fires no hook: the next one would say it, too late for the bar
            self.effort = m.group(1)
            self.push_status()
        # The Stop hook (handled before claude sent this) already told the daemon. A result without one is an
        # interrupt, a built-in command, ...: the daemon is told from here, which is a confirmation, not a guess.
        # Not if a prompt was written meanwhile: this result belongs to the turn before it.
        stopped, self.stopped = self.stopped, False   # (this turn's: the next may end with no Stop)
        term = str(f.get("terminal_reason") or "")
        # (Interrupted after a Stop: one of the user's Stop hooks sent Claude on working, so that Stop wasn't the end.)
        if self.pending_start or (stopped and not term.startswith("aborted")):
            return
        origin = f.get("origin") if isinstance(f.get("origin"), dict) else {}   # who started the turn, if not a prompt
        reason = "interrupted" if term.startswith("aborted") else "command" if f.get("num_turns") == 0 else "ended"
        # Through hookq, behind the callbacks queued before this frame: posted from here it would overtake a PostToolUse
        # still waiting there, which would then set a finished turn "working" again.
        with self.hook_cv:
            self.hookq.append((None, {"post": {
                "type": "turn_ended", "session": self.name, "session_id": self.sid, "reason": reason,
                "is_error": bool(f.get("is_error")), "terminal_reason": term, "origin": origin.get("kind"),
                "result": core.clip(f.get("result"), 4000) if isinstance(f.get("result"), str) else None}}))
            self.hook_cv.notify_all()

    def learn_commands(self, cmds):
        """claude's list of commands (built-ins, skills, plugins' commands): kept as the phone offers them."""
        if isinstance(cmds, list):
            self.commands = [{"name": c["name"], "description": str(c.get("description") or "")[:140],
                              "hint": str(c.get("argumentHint") or "")[:60]}
                             for c in cmds if isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"]]

    def info(self):
        """What the daemon needs to offer commands and settings (served to it on the socket; it asks, so a daemon
        restart loses nothing). Until claude has answered `initialize` there is nothing to offer: an error, so the daemon
        neither caches an empty list nor tells the phone the session has no commands."""
        if not self.ready:
            raise RuntimeError("claude is still starting")
        return {"ok": True, "commands": self.commands, "models": self.model_list, "mode": self.mode,
                "model": self.model_id, "effort": self.effort, "fast": self.fast, "fast_reason": self.fast_reason}

    def applied(self, req, resp):
        """A control request of the daemon went through: what the status line shows follows at once (claude would
        only say it at the next turn or hook)."""
        sub = req.get("subtype")
        if sub == "set_model" and isinstance(resp.get("model"), str):
            self.model_id = resp["model"]
        elif sub == "set_permission_mode" and isinstance(resp.get("mode"), str):
            self.mode = resp["mode"]
        elif sub == "apply_flag_settings" and isinstance(req.get("settings"), dict):
            lvl = req["settings"].get("effortLevel")
            if isinstance(lvl, str):
                self.effort = lvl
        else:
            return
        self.push_status()

    # ------------------------------------------------------------ hooks
    def hook_loop(self):
        """Hook callbacks one at a time, in order (the daemon must see them in order): claude waits for each answer."""
        while True:
            with self.hook_cv:
                while not self.hookq and not self.closing:
                    self.hook_cv.wait(0.5)
                if not self.hookq:
                    return
                rid, req = self.hookq.popleft()
            if rid in self.cancelled:   # claude no longer waits for it (control_cancel_request): don't run or answer it
                self.cancelled.discard(rid)
                payload = req.get("input") if isinstance(req.get("input"), dict) else {}
                if payload.get("hook_event_name") in ("Stop", "StopFailure") and not payload.get("agent_id"):
                    self.run_hook(payload)   # ... but the turn did end, and on_result leaves saying so to this hook
                continue
            payload = req.get("input") if isinstance(req.get("input"), dict) else {}
            if "post" in req:   # a message for the daemon that must stay in order with the callbacks (on_result)
                self.outbox.post(req["post"])
            elif rid is None:   # a synthesized one: nobody to answer
                self.run_hook(payload)
            else:
                self.respond(rid, self.run_hook(payload) or {"continue": True})

    def run_hook(self, payload):
        event = payload.get("hook_event_name")
        self.learn(payload.get("session_id"), payload.get("transcript_path"))
        if isinstance(payload.get("effort"), dict) and payload["effort"].get("level") != self.effort:
            self.effort = payload["effort"].get("level")
            self.push_status()
        if event == "UserPromptSubmit" and not payload.get("agent_id"):
            self.pending_start = False
        try:
            out = hook.handle(self.name, payload, post=self.outbox.post, ask=self.outbox.ask, context=False)
            if event == "SessionStart":
                self.note_due = True
            elif event == "UserPromptSubmit" and not payload.get("agent_id") and self.note_due:
                # What a TUI session gets as SessionStart context, as UserPromptSubmit context: not in the system prompt
                self.note_due = False
                from . import issues
                note = issues.context_for(self.name)
                if note:
                    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": note}}
            return out
        except Exception as e:
            print(f"grovy sdk-run: hook {event}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return None

    def can_use_tool(self, rid, req):
        """claude asks whether a tool may run: the daemon's permission request (the phone's card). Waits for the
        user, however long it takes; a connection lost to a daemon restart is simply opened again."""
        payload = {"hook_event_name": "PermissionRequest", "session_id": self.sid, "transcript_path": self.transcript,
                   "cwd": self.cwd, "tool_name": req.get("tool_name"), "tool_input": req.get("input"),
                   "permission_suggestions": req.get("permission_suggestions"), "tool_use_id": req.get("tool_use_id")}
        for k in ("agent_id", "blocked_path", "decision_reason", "title", "description"):
            if req.get(k) is not None:
                payload[k] = req[k]
        try:
            out = hook.handle(self.name, payload, post=self.outbox.post, context=False,
                              ask=lambda msg, timeout: self.ask_permission(rid, msg))
        except Exception as e:   # this thread dying would leave claude waiting forever for an answer: no decision is a deny
            print(f"grovy sdk-run: permission request: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            out = None
        self.perm_socks.pop(rid, None)
        if rid in self.cancelled:   # claude no longer waits for an answer
            self.cancelled.discard(rid)
            return
        decision = ((out or {}).get("hookSpecificOutput") or {}).get("decision") or {}
        if decision.get("behavior") == "allow":
            for u in decision.get("updatedPermissions") if isinstance(decision.get("updatedPermissions"), list) else []:   # a plan approved with a mode (store.choose_plan)
                if isinstance(u, dict) and u.get("type") == "setMode" and isinstance(u.get("mode"), str):
                    self.mode = u["mode"]
                    self.push_status()
            self.respond(rid, {"behavior": "allow", "updatedInput": decision.get("updatedInput", req.get("input") or {}),
                               **({"updatedPermissions": decision["updatedPermissions"]}
                                  if isinstance(decision.get("updatedPermissions"), list) else {})})
        else:   # an explicit deny, or no decision at all (the request ended with nobody answering): never an allow
            self.respond(rid, {"behavior": "deny", "interrupt": False,
                               "message": decision.get("message") or "No decision was made from the grovy web interface."})

    def ask_permission(self, rid, msg):
        """The daemon's answer to a permission request. Retries over a restart; raises OSError once cancelled."""
        while not self.closing:
            if rid in self.cancelled:
                raise OSError("cancelled")
            if not self.outbox.flush(2):   # everything before it first: a late UserPromptSubmit would undo needs_input
                continue
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.perm_socks[rid] = s
            try:
                if rid in self.cancelled:   # withdrawn between the check above and the socket being findable
                    raise OSError("cancelled")
                s.settimeout(5)
                s.connect(core.sock_path())
                if rid in self.cancelled:   # ... or while connecting: nobody shut this socket down
                    raise OSError("cancelled")
                s.settimeout(None)
                s.sendall(json.dumps(msg).encode() + b"\n")
                data = b""
                while not data.endswith(b"\n"):
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                if data.strip():
                    return json.loads(data)
            except (OSError, ValueError):
                pass
            finally:
                s.close()
            if rid in self.cancelled:   # control_cancel_request closed it
                raise OSError("cancelled")
            time.sleep(1)   # no answer (the daemon went away): ask again
        raise OSError("closing")

    # ------------------------------------------------------------ status line
    def rate_limits(self, info):
        wins = (info or {}).get("unifiedWindows") if isinstance(info, dict) else None
        if isinstance(wins, dict):
            for k in ("five_hour", "seven_day"):
                w = wins.get(k)
                if isinstance(w, dict) and isinstance(w.get("utilization"), (int, float)):
                    self.limits[k] = {"used_percentage": w["utilization"] * 100, "resets_at": w.get("resetsAt")}
            self.push_status()

    def push_status(self):
        """The same message `grovy statusline` sends for a TUI session (hook.STATUS_FIELDS), built from the stream."""
        used = self.context
        data = {"model": {"id": self.model_id, "display_name": self.models.get(self.model_id) or self.model_id}
                if self.model_id else None,
                "effort": {"level": self.effort} if self.effort else None, "fast_mode": self.fast,
                "context_window": {"used_percentage": used, "remaining_percentage": 100 - used,
                                   "context_window_size": self.context_max,
                                   "current_usage": {"input_tokens": self.context_tokens}}
                if used is not None else None,
                "rate_limits": dict(self.limits) or None, "cwd": self.cwd, "session_id": self.sid,
                "permission_mode": self.mode}
        self.outbox.post({"type": "statusline", "session": self.name,
                          "data": {k: data.get(k) for k in hook.STATUS_FIELDS}})

    def status_loop(self):
        """After each turn: how full the context is (a control request answers, "summary" makes no model call)."""
        while True:
            self.ctx_ev.wait()
            self.ctx_ev.clear()
            if self.closing or self.proc.poll() is not None:
                return
            try:
                r = self.request({"subtype": "get_context_usage", "mode": "summary"}, timeout=15)
                if isinstance(r.get("percentage"), (int, float)):
                    self.context = max(0, min(100, int(r["percentage"])))
                    self.context_tokens, self.context_max = r.get("totalTokens"), r.get("maxTokens")
                    self.push_status()
            except RuntimeError:
                pass

    # ------------------------------------------------------------ the daemon's commands
    def serve_commands(self):
        runner = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    msg = json.loads(self.rfile.readline(8 * 1024 * 1024))
                    reply = runner.command(msg if isinstance(msg, dict) else {})
                except ValueError:
                    reply = {"error": "malformed command"}
                except RuntimeError as e:
                    reply = {"error": str(e)}
                try:
                    self.wfile.write(json.dumps(reply).encode() + b"\n")
                    self.wfile.flush()
                except OSError:
                    pass

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        path = core.sdk_sock_path(self.name)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        try:
            os.unlink(path)
        except OSError:
            pass
        self.server = Server(path, Handler)
        os.chmod(path, 0o600)
        self.sock_ino = os.stat(path).st_ino   # to tell our socket from a successor's at the same path (see finish)
        threading.Thread(target=self.server.serve_forever, daemon=True, name="grovy-sdk-sock").start()

    def command(self, msg):
        op = msg.get("op")
        if op == "prompt":
            text = msg.get("text")
            if not isinstance(text, str) or not text.strip():
                raise RuntimeError("empty prompt")
            self.pending_start = True   # until claude says it is running (a result before that is the last turn's)
            self.cmd_turn = text.lstrip().startswith(("/compact", "/clear"))
            mid = msg.get("uuid")   # the daemon's handle on this message, to withdraw it (op "unsend") while it is unread
            frame = {"type": "user", "message": {"role": "user", "content": text},
                     "parent_tool_use_id": None, "session_id": "default"}
            if isinstance(mid, str) and UUID_RE.fullmatch(mid):
                frame["uuid"] = mid
            try:
                self.send(frame)
            except (OSError, ValueError) as e:
                self.pending_start = False
                raise RuntimeError(f"claude isn't accepting input: {e}")
            return {"ok": True}
        if op == "unsend":
            mid = msg.get("uuid")
            if not isinstance(mid, str) or not UUID_RE.fullmatch(mid):
                raise RuntimeError("unsend: needs the prompt's uuid")
            # claude answers cancelled=false for a message it has already read (or never had): nothing to withdraw
            resp = self.request({"subtype": "cancel_async_message", "message_uuid": mid}, timeout=10)
            cancelled = resp.get("cancelled") is True
            if cancelled:
                self.pending_start = False   # this prompt will never start a turn
            return {"ok": True, "cancelled": cancelled, "state": self.claude_state}
        if op == "interrupt":
            # like the TUI's Esc, end the turn only: without this an interrupt also stops running background agents
            self.request({"subtype": "interrupt", "spare_background_tasks": True}, timeout=10)
            return {"ok": True}
        if op == "control":
            req = msg.get("request")
            if not isinstance(req, dict) or not isinstance(req.get("subtype"), str):
                raise RuntimeError("control: request needs a subtype")
            resp = self.request(req, timeout=msg.get("timeout") or CONTROL_TIMEOUT)
            self.applied(req, resp)
            return {"ok": True, "response": resp}
        if op == "info":
            return self.info()
        raise RuntimeError(f"unknown command {op!r}")

    # ------------------------------------------------------------ the process
    def run(self):
        argv, sid = claude_argv(self.name, self.extra)
        env = dict(os.environ, CLAUDE_CODE_SDK_READS_SESSION_STATE="1")   # session_state_changed frames
        env.pop("CLAUDECODE", None)
        self.serve_commands()
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
                                     encoding="utf-8", env=env, cwd=self.cwd)   # stderr: this pane
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self.proc.terminate())
        print(f"grovy sdk-run {self.name}: claude pid {self.proc.pid}, session {sid}", flush=True)
        for fn in (self.reader, self.hook_loop, self.status_loop):
            threading.Thread(target=fn, daemon=True, name=fn.__name__).start()
        try:
            init = self.request({"subtype": "initialize", "hooks": {
                ev: [{"matcher": None, "hookCallbackIds": ["cb_" + ev]}] for ev in HOOK_EVENTS}}, timeout=120)
        except RuntimeError as e:
            print(f"grovy sdk-run: claude didn't start: {e}", file=sys.stderr, flush=True)
            self.proc.terminate()
            return self.finish(1)
        for m in init.get("models") or []:
            if isinstance(m, dict) and m.get("resolvedModel"):
                self.models[m["resolvedModel"]] = m.get("displayName") or m["resolvedModel"]
        self.model_list = [{k: m[k] for k in MODEL_KEYS if k in m} for m in init.get("models") or []
                           if isinstance(m, dict) and isinstance(m.get("value"), str)]
        self.learn_commands(init.get("commands"))
        if not self.model_id:   # claude names it (system/init) only with the first message: until then, what it will use
            # With no --model, claude's own choice (settings.json, env) is not the list's "default" entry (that is
            # Opus): unknown until the first message names it, never guessed.
            want = next((a[len("--model="):] for a in argv if a.startswith("--model=")), None) or \
                (argv[argv.index("--model") + 1] if "--model" in argv[:-1] else None)
            hit = next((m for m in self.model_list if m["value"] == want and m.get("resolvedModel")), None)
            self.model_id = hit["resolvedModel"] if hit else None
        self.mode = init.get("current_permission_mode") or self.mode
        self.fast = init.get("fast_mode_state") == "on"
        self.fast_reason = init.get("fast_mode_disabled_reason")
        self.ready = True
        self.learn(sid)
        fork = "--fork-session" in self.extra
        source = "resume" if claude.split_resume(self.extra)[1] and not fork else "startup"
        with self.hook_cv:   # claude never sends SessionStart at startup to a stream: say it ourselves, in order
            self.hookq.append((None, {"input": {"hook_event_name": "SessionStart", "session_id": self.sid,
                                                "transcript_path": self.transcript, "cwd": self.cwd,
                                                "source": source}}))
            self.hook_cv.notify_all()
        self.push_status()
        return self.finish(self.proc.wait())

    def finish(self, code):
        self.closing = True
        with self.hook_cv:
            self.hook_cv.notify_all()
        self.ctx_ev.set()
        for s in list(self.perm_socks.values()):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.outbox.flush(5)
        try:   # only our own file: a restart starts the next runner of this name before this one has finished, and
            # it has replaced the socket at this path (after a rename the file isn't here: it stays, a dead socket)
            if os.stat(self.server.server_address).st_ino == self.sock_ino:
                os.unlink(self.server.server_address)
        except OSError:
            pass
        if code:
            print(f"grovy sdk-run {self.name}: claude exited with code {code}", file=sys.stderr, flush=True)
        return code or 0


def main(name, extra_args):
    """`grovy sdk-run NAME [-- CLAUDE_ARGS...]`: run an SDK session until its claude exits."""
    if not core.valid_name(name):
        print(f"grovy sdk-run: invalid session name {name!r}", file=sys.stderr)
        return 2
    return Runner(name, extra_args).run()
