"""Rewind (built-in plugin): the daemon side of extensions/rewind.js.

"Rewind to here" on one of your messages starts a NEW session from a copy of the conversation cut just before that
message, and hands you the message back to edit. The original session and its transcript are never touched (no
in-place rewind: Claude Code doesn't re-read a transcript it is running on). Files are not restored: only the
conversation is rewound. Claude Code's own transcript format is undocumented; a line that doesn't parse is dropped.

Route: POST fork {session, prompt, ts}: prompt and ts (seconds) are the message's text and time as the page has them;
the record is the one with that text nearest in time, so repeated messages ("continue") are told apart.
"""
import datetime
import json
import os
import uuid

MAX_BYTES = 50 << 20   # a bigger conversation is refused: it is read whole


def human_text(rec):
    """The text of a record that is a message you typed, else None (tool results, subagent and system prompts)."""
    if rec.get("type") != "user" or rec.get("isSidechain") or rec.get("isMeta") or rec.get("toolUseResult") is not None:
        return None
    if (rec.get("origin") or {}).get("kind") not in (None, "human"):
        return None
    c = (rec.get("message") or {}).get("content")
    if isinstance(c, list):
        if any(not isinstance(b, dict) or b.get("type") not in ("text", "image") for b in c):
            return None   # a tool_result (or anything unknown) is not a message of yours
        c = "".join(b.get("text", "") for b in c if b["type"] == "text")
    return c if isinstance(c, str) else None


def when(rec):
    try:
        return datetime.datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, AttributeError):
        return None


def parse(path):
    """The transcript's records, in order (lines that aren't JSON objects are dropped, never guessed)."""
    if os.path.getsize(path) > MAX_BYTES:
        raise ValueError("this conversation is too large to rewind")
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def find(recs, prompt, ts):
    """Index of your message with this text nearest in time to ts, or None."""
    best = None
    for i, r in enumerate(recs):
        t = human_text(r)
        if t is None or t.strip() != prompt.strip():
            continue
        d = abs((when(r) or 0) - ts)
        if best is None or d < best[0]:
            best = (d, i)
    return best and best[1]


def cut(recs, i, sid):
    """The records before index i, as JSONL lines for the new conversation `sid`, or None when no message of yours or
    answer of Claude's would be left (there is nothing to rewind to: just start a new session)."""
    keep = recs[:i]
    if not any(r.get("type") in ("user", "assistant") for r in keep):
        return None
    for r in keep:
        if r.get("sessionId"):
            r["sessionId"] = sid
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep)


def setup(grovy):
    @grovy.route("POST", "fork")
    def fork(request):
        b = request.body or {}
        session, prompt, ts = b.get("session"), b.get("prompt"), b.get("ts")
        if not isinstance(session, str) or not isinstance(prompt, str) or type(ts) not in (int, float):
            return 400, {"error": "session, prompt and ts are needed"}
        conv = grovy.conversation(session)
        if not conv:
            return 409, {"error": "no saved conversation to rewind (yet): wait for Claude's first reply"}
        try:
            recs = parse(conv["path"])
        except (OSError, ValueError) as e:
            return 409, {"error": f"can't read the conversation: {e}"}
        i = find(recs, prompt, ts)
        if i is None:
            return 404, {"error": "that message isn't in the saved conversation (a compacted or cleared one?)"}
        sid = str(uuid.uuid4())
        text = cut(recs, i, sid)
        if text is None:
            return 409, {"error": "nothing comes before that message: start a new session instead"}
        dst = os.path.join(os.path.dirname(conv["path"]), sid + ".jsonl")
        with open(dst, "w", encoding="utf-8") as f:
            f.write(text)
        stem = session[:26] + "-rw"
        for n in range(1, 10):
            name = stem + (str(n) if n > 1 else "")
            code, msg = grovy.start_session(name, conv["cwd"], resume=sid)
            if code != 409 or "taken" not in str(msg):
                break
        if code != 200:
            os.unlink(dst)   # no session came of it: leave no stray conversation behind
            return code, {"error": msg}
        return {"name": name}
