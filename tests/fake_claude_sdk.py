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
"/clear"          like claude's: new session id, SessionStart(clear) callback, empty result
"/context"        a local command: result text only, no hooks
anything else     UserPromptSubmit, Stop, result
"""
import json
import os
import sys
import time
import uuid

LOG = open(os.environ["FAKE_LOG"], "a")
ARGV = sys.argv[1:]
SID = ARGV[ARGV.index("--session-id") + 1] if "--session-id" in ARGV else ARGV[ARGV.index("--resume") + 1]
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


def state(s):
    out({"type": "system", "subtype": "session_state_changed", "state": s, "sdk_host_only": True, "session_id": SID})


def ctl_reply(m):
    """Answer a control request of the runner's."""
    sub = m["request"]["subtype"]
    body = {"percentage": 42, "totalTokens": 1, "maxTokens": 400000} if sub == "get_context_usage" else \
        {"models": [{"value": "haiku", "resolvedModel": "claude-haiku-5-5", "displayName": "Haiku 5.5"}]} \
        if sub == "initialize" else {"still_queued": []} if sub == "interrupt" else {}
    out({"type": "control_response", "response": {"subtype": "success", "request_id": m["request_id"], "response": body}})


def wait_for(rid):
    while True:
        m = recv()
        if m.get("type") == "control_response" and m["response"]["request_id"] == rid:
            return m["response"].get("response")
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
    if text.startswith("/"):
        init_frame()
        return result("## Context Usage\n42%", num_turns=0)
    callback("UserPromptSubmit", prompt=text, effort={"level": "high"})
    init_frame()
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
