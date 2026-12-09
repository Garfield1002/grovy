"""The hook adapter: Claude Code runs `grovy hook NAME` for every hook event (and `grovy statusline`)."""
import json
import os
import subprocess
import sys

from . import claude, client, core, sessions


STATUS_FIELDS = ("model", "effort", "fast_mode", "context_window", "rate_limits", "cwd", "session_id",
                 "permission_mode")   # (the last: only an SDK runner knows it; the TUI's status line has none)


def cmd_statusline(name):
    """Called by Claude Code (often) with its status JSON on stdin. Forward a trimmed copy to the daemon,
    then print the user's own status line for the same input. Never fails loudly."""
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if core.valid_name(name) and isinstance(data, dict):
        try:
            client.sock_request({"type": "statusline", "session": name,
                                 "data": {k: data.get(k) for k in STATUS_FIELDS}}, timeout=0.3, wait_reply=False)
        except OSError:
            pass
    reg = sessions.registry() if core.valid_name(name) else {}
    project = (reg.get(sessions.canonical_name(reg, name)) or {}).get("cwd") if core.valid_name(name) else None
    own = claude.user_statusline(project)
    if own:
        cwd = data.get("cwd") if isinstance(data, dict) and isinstance(data.get("cwd"), str) else None
        try:
            r = subprocess.run(["/bin/sh", "-c", own["command"]], input=raw, capture_output=True, text=True,
                               timeout=5, cwd=cwd if cwd and os.path.isdir(cwd) else None)
            sys.stdout.write(r.stdout)
        except (OSError, subprocess.SubprocessError):
            pass
    return 0


def permission_output(behavior, message=None, updated_input=None, updated_permissions=None):
    decision = {"behavior": behavior}
    if behavior == "allow" and isinstance(updated_input, dict):
        decision["updatedInput"] = updated_input  # e.g. AskUserQuestion answers from the phone
    if behavior == "allow" and isinstance(updated_permissions, list):
        decision["updatedPermissions"] = updated_permissions   # SDK sessions: a plan's approval sets the mode
    if behavior == "deny":
        decision["message"] = message or "Denied from the grovy web interface."
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}


def _post(msg):
    client.sock_request(msg, timeout=2.0, wait_reply=False)


def _ask(msg, timeout):
    return client.sock_request(msg, timeout=timeout)


def handle(name, payload, post=_post, ask=_ask, context=True):
    """One hook event of session `name`: tell the daemon, and return the hook's output (a dict) or None for "no
    opinion". Shared by the CLI hook (`cmd_hook`, Claude's TUI) and the SDK runner (grovylib/sdkrun.py, which feeds it
    the callbacks of the stream protocol), so both behave alike. `post(msg)` sends without waiting for an answer and
    `ask(msg, timeout)` waits for one; both raise OSError (ask also ValueError) when the daemon can't be reached: the
    defaults are the daemon's socket, the runner passes its ordered outbox. `context=False`: no SessionStart context
    (the SDK session already got it as its system prompt).

    Every failure path returns None: Claude carries on normally and, for PermissionRequest, shows its usual terminal
    dialog (TUI)."""
    if not core.valid_name(name):
        print(f"grovy hook: invalid session name {name!r}", file=sys.stderr)
        return None
    event = payload.get("hook_event_name")
    if event not in claude.HOOK_EVENTS:
        return None
    if payload.get("agent_id") and event not in claude.SUBAGENT_EVENTS and core.env("SUBAGENT_HOOKS", "0") != "1":
        # Fired inside a subagent (verified: such hooks carry agent_id/agent_type, and the parent's session_id).
        return None
    if payload.get("agent_id") and event == "PostToolUse":
        # A subagent's tool call: only "what is it doing" for the background list, never session state (a
        # background subagent's PostToolUse can arrive after the parent's Stop). The bulky output isn't needed.
        resp = payload.get("tool_response")
        bid = resp.get("backgroundTaskId") if isinstance(resp, dict) else None
        payload = {**payload, "tool_response": {"backgroundTaskId": bid} if isinstance(bid, str) else None}
    if event == "SessionStart" and isinstance(payload.get("session_id"), str):
        # Recorded here, not only in the daemon, so `grovy resume` works even if grovyd was down.
        try:
            with sessions.registry_locked() as reg:
                canon = sessions.canonical_name(reg, name)  # a renamed session's Claude still reports its old name
                if canon in reg:
                    reg[canon]["claude_session_id"] = payload["session_id"]
        except OSError as e:
            print(f"grovy hook: registry update failed: {e}", file=sys.stderr)
    msg = {"type": "hook", "session": name, "event": payload, "pid": os.getppid()}
    if event == "PostToolUse" and not payload.get("agent_id"):
        # Steering: messages sent from the phone while Claude works come back here and are handed to Claude.
        try:
            reply = ask({**msg, "want_steer": True}, 3.0)
        except (OSError, ValueError) as e:
            print(f"grovy hook: daemon unreachable ({e}); event not recorded", file=sys.stderr)
            return None
        steer = (reply or {}).get("steer")
        if isinstance(steer, str) and steer:
            return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": steer}}
        return None
    if event != "PermissionRequest":
        try:
            post(msg)
        except OSError as e:
            print(f"grovy hook: daemon unreachable ({e}); event not recorded", file=sys.stderr)
        if event == "SessionStart" and context:   # also after /clear and /compact
            text = claude.session_context(name)
            if text:
                return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
        return None
    try:
        reply = ask(msg, core.PERMISSION_TIMEOUT + 10)
    except (OSError, ValueError) as e:
        print(f"grovy hook: no remote decision ({e}); falling back to terminal", file=sys.stderr)
        return None
    behavior = (reply or {}).get("decision")
    if behavior in ("allow", "deny"):
        return permission_output(behavior, reply.get("message"), reply.get("updated_input"),
                                 reply.get("updated_permissions"))
    return None


def cmd_hook(name):
    """Read one hook event from stdin and print the hook's output. stdout is reserved for protocol output;
    diagnostics -> stderr. Every failure path exits 0 with no output (see `handle`)."""
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except ValueError as e:
        print(f"grovy hook: malformed input: {e}", file=sys.stderr)
        return 0
    out = handle(name, payload)
    if out is not None:
        sys.stdout.write(json.dumps(out))
        sys.stdout.flush()
    return 0
