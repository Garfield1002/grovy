#!/usr/bin/env python3
"""A fake `claude -p --input-format stream-json ...` for tests/test_sdk.py: speaks the stream protocol (see
docs/DESIGN.md "SDK sessions"), driven by the prompt text. Everything it receives is appended to $FAKE_LOG.

prompt contains   what the turn does
"tool"            a PostToolUse callback (its reply is logged)
"perm"            a can_use_tool request (the reply is logged)
"plan"            ExitPlanMode, "ask" AskUserQuestion (same: the reply is logged)
"permint"         a can_use_tool request, then waits: an interrupt cancels it (control_cancel_request) and ends the turn
"cancel"          a can_use_tool request that claude withdraws itself at once (the turn goes on for a second)
"hang"            waits for an interrupt (result aborted_streaming, no Stop)
"agents"          leaves background agents running: from then on claude says neither "running" nor "idle" again
"limit"           StopFailure(rate_limit), as when the usage limit is reached; claude doesn't wait for its answer
"limit storm"     ... and then a notification of its own is filed, slowly enough for a prompt to arrive meanwhile
"blocked"         a Stop that a Stop hook of the user's blocks: the turn goes on (with "hang", until an interrupt)
"<task-notif..."  with "filed" in it: what claude does with an agent's failure once the limit has stopped it: UserPromptSubmit,
                  then an empty result, with no model turn and no Stop
"/clear"          like claude's: new session id, SessionStart(clear) callback, empty result
"/context"        a local command: result text only, no hooks; "/effort X" answers like claude; "/boom" is an error result
anything else     UserPromptSubmit, Stop, result
"""
import json
import os
import sys
import time
import uuid

LOG = open(os.environ["FAKE_LOG"], "a")
ARGV = sys.argv[1:]
RESUME = [a for a in ARGV if a in ("-c", "--continue", "-r", "--resume") or a.startswith("--resume=")]
if "--session-id" in ARGV and RESUME and "--fork-session" not in ARGV:   # what claude 2.1.335 does
    sys.exit("Error: --session-id can only be used with --continue or --resume if --fork-session is also specified.")
if "--session-id" in ARGV:
    SID = ARGV[ARGV.index("--session-id") + 1]
elif "--resume" in ARGV:
    SID = ARGV[ARGV.index("--resume") + 1]
elif "-r" in ARGV:
    SID = ARGV[ARGV.index("-r") + 1]
else:
    SID = next((a[len("--resume="):] for a in ARGV if a.startswith("--resume=")), None) or str(uuid.uuid4())
CWD = os.getcwd()
N = [0]


def log(o):
    LOG.write(json.dumps(o) + "\n")
    LOG.flush()


log({"argv": ARGV})


def out(o):
    sys.stdout.write(json.dumps(o) + "\n")
    sys.stdout.flush()


def recv():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    m = json.loads(line)
    log({"in": m})
    return m


AGENTS = [False]


def state(s):
    if AGENTS[0]:
        return
    out({"type": "system", "subtype": "session_state_changed", "state": s, "sdk_host_only": True, "session_id": SID})


MODELS = [
    {"value": "default", "resolvedModel": "claude-opus-5-5", "displayName": "Default (recommended)",
     "description": "Opus 5.5", "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"],
     "supportsAutoMode": True, "supportsFastMode": True, "extra": "dropped"},
    {"value": "haiku", "resolvedModel": "claude-haiku-5-5", "displayName": "Haiku 5.5", "description": "Fastest",
     "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high"], "supportsAutoMode": False},
    {"value": "sonnet", "resolvedModel": "claude-sonnet-5-5", "displayName": "Sonnet 5.5", "description": "Everyday",
     "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"], "supportsAutoMode": True}]
COMMANDS = [{"name": n, "description": "the " + n + " command", "argumentHint": h} for n, h in (
    ("context", ""), ("model", "[model]"), ("effort", "[level]"), ("clear", ""), ("compact", ""), ("rename", "[name]"),
    ("usage", ""), ("my-skill", "")) ]


HELD = {}   # user messages that arrived mid-turn (claude queues them), by uuid: cancel_async_message withdraws one


def ctl_reply(m):
    """Answer a control request of the runner's (or the daemon's, through it)."""
    req = m["request"]
    sub = req["subtype"]
    if sub == "get_context_usage":
        body = {"percentage": 42, "totalTokens": 1, "maxTokens": 400000}
    elif sub == "initialize":
        body = {"models": MODELS, "commands": COMMANDS, "current_permission_mode": "default", "fast_mode_state": "off",
                "fast_mode_disabled_reason": "sdk_opt_in_required"}
    elif sub == "interrupt":
        body = {"still_queued": []}
    elif sub == "cancel_async_message":
        body = {"cancelled": HELD.pop(req["message_uuid"], None) is not None}
    elif sub == "set_model":
        body = {"model": next((x["resolvedModel"] for x in MODELS if x["value"] == req["model"]), req["model"])}
    elif sub == "set_permission_mode":
        body = {"mode": req["mode"]}
    else:
        body = {}
    out({"type": "control_response", "response": {"subtype": "success", "request_id": m["request_id"], "response": body}})
    if sub == "set_permission_mode":
        out({"type": "system", "subtype": "status", "status": None, "permissionMode": req["mode"], "session_id": SID})
    if sub == "set_model":
        out({"type": "system", "subtype": "commands_changed", "commands": COMMANDS})   # (a reload's)


def wait_for(rid):
    while True:
        m = recv()
        if m.get("type") == "control_response" and m["response"]["request_id"] == rid:
            return m["response"].get("response")
        if m.get("type") == "user":
            HELD[m.get("uuid") or str(uuid.uuid4())] = m
        if m.get("type") == "control_request":
            ctl_reply(m)


def request(req):
    N[0] += 1
    rid = f"fake-{N[0]}"
    out({"type": "control_request", "request_id": rid, "request": req})
    return wait_for(rid)


def callback(event, **extra):
    inp = {"session_id": SID, "transcript_path": f"/t/{SID}.jsonl", "cwd": CWD, "hook_event_name": event, **extra}
    return request({"subtype": "hook_callback", "callback_id": "cb_" + event, "input": inp})


def init_frame():
    out({"type": "system", "subtype": "init", "cwd": CWD, "session_id": SID, "model": "claude-haiku-5-5"})


def result(text, **kw):
    out({"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": SID,
         "num_turns": 1, **kw})
    state("idle")


def turn(text):
    global SID
    state("running")
    out({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "five_hour": {"utilization": 0.25, "resetsAt": 1796752800}, "seven_day": {"utilization": 0.5, "resetsAt": 1797130800}}}})
    if text.startswith("/clear"):
        callback("SessionEnd", reason="clear")
        SID = str(uuid.uuid4())
        callback("SessionStart", source="clear", model="haiku")
        init_frame()
        return result("", num_turns=0)
    if text.startswith("/effort "):
        init_frame()
        return result("Set effort level to " + text.split()[1] + " (this session only)", num_turns=0)
    if text.startswith("/boom"):
        init_frame()
        return result("it failed", num_turns=0, is_error=True)
    if text.startswith("/"):
        init_frame()
        return result("## Context Usage\n42%", num_turns=0)
    callback("UserPromptSubmit", prompt=text, effort={"level": "high"})
    init_frame()
    if "agents" in text:
        AGENTS[0] = True
    if text.startswith("<task-notification>") and "filed" in text:
        return result("", num_turns=0, origin={"kind": "task-notification"})
    if "limit" in text:
        N[0] += 1
        out({"type": "control_request", "request_id": f"fake-{N[0]}", "request": {
            "subtype": "hook_callback", "callback_id": "cb_StopFailure", "input": {
                "session_id": SID, "transcript_path": f"/t/{SID}.jsonl", "cwd": CWD, "hook_event_name": "StopFailure",
                "error": "rate_limit", "last_assistant_message": "You've hit your 5-hour limit"}}})
        result("You've hit your 5-hour limit", is_error=True, terminal_reason="api_error")
        if "storm" in text:
            time.sleep(0.5)
            callback("UserPromptSubmit", prompt="<task-notification>\n<task-id>y</task-id> filed by claude")
            init_frame()
            time.sleep(0.5)
            result("", num_turns=0, origin={"kind": "task-notification"})
        return
    if "blocked" in text:
        callback("Stop", last_assistant_message="not yet", background_tasks=[])
        callback("PostToolUse", tool_name="Bash", tool_input={"command": "echo on"}, tool_response={"stdout": "on"})
    if "tool" in text:
        callback("PostToolUse", tool_name="Bash", tool_input={"command": "echo hi"}, tool_response={"stdout": "hi"})
    if "perm" in text and "permint" not in text:
        state("requires_action")
        inp = {"file_path": "/x/a.txt", "content": "hi"}
        request({"subtype": "can_use_tool", "tool_name": "Write", "input": inp, "tool_use_id": "toolu_1",
                 "permission_suggestions": [{"type": "setMode", "mode": "acceptEdits"}]})
        state("running")
    for word, tool, inp in (("plan", "ExitPlanMode", {"plan": "# Plan\n1. do it", "planFilePath": "/p.md"}),
                            ("ask", "AskUserQuestion", {"questions": [{"question": "Which color?", "header": "Color",
                                 "options": [{"label": "Red", "description": "r"}, {"label": "Blue", "description": "b"}],
                                 "multiSelect": False}]})):
        if word in text:
            state("requires_action")
            request({"subtype": "can_use_tool", "tool_name": tool, "input": inp, "tool_use_id": "toolu_" + word,
                     "requires_user_interaction": True})
            state("running")
    if "permint" in text or "cancel" in text:
        state("requires_action")
        N[0] += 1
        rid = f"fake-{N[0]}"
        out({"type": "control_request", "request_id": rid, "request": {
            "subtype": "can_use_tool", "tool_name": "Write", "input": {"file_path": "/x/b.txt"}, "tool_use_id": "toolu_2"}})
        if "cancel" in text:
            time.sleep(0.7)   # long enough for the card to show
            out({"type": "control_cancel_request", "request_id": rid})
            time.sleep(1.5)
            return result(None, subtype="error_during_execution", is_error=True, terminal_reason="aborted_tools")
        while True:
            m = recv()
            if m.get("type") == "control_request" and m["request"]["subtype"] == "interrupt":
                out({"type": "control_cancel_request", "request_id": rid})
                ctl_reply(m)
                return result(None, subtype="error_during_execution", is_error=True, terminal_reason="aborted_streaming")
            if m.get("type") == "control_request":
                ctl_reply(m)
    if "hang" in text:
        while True:
            m = recv()
            if m.get("type") == "user":
                HELD[m.get("uuid") or str(uuid.uuid4())] = m
            if m.get("type") == "control_request" and m["request"]["subtype"] == "interrupt":
                ctl_reply(m)
                return result(None, subtype="error_during_execution", is_error=True, terminal_reason="aborted_streaming")
            if m.get("type") == "control_request":
                ctl_reply(m)
    callback("Stop", last_assistant_message="done: " + text, background_tasks=[])
    result("done: " + text)


while True:
    m = recv()
    if m.get("type") == "control_request":
        ctl_reply(m)
    elif m.get("type") == "user":
        c = m["message"]["content"]
        turn(c if isinstance(c, str) else c[0]["text"])
        while HELD:   # what was queued meanwhile, unless withdrawn, runs as turns of its own
            c = HELD.pop(next(iter(HELD)))["message"]["content"]
            turn(c if isinstance(c, str) else c[0]["text"])
