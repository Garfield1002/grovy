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
import math
import os
import re
import uuid

MAX_BYTES = 200 << 20   # a bigger conversation is refused (it is read line by line, but the route has 30 s)
# What grovyd's event log (core.clip) appends to a prompt over 20000 characters: the page's copy of it ends this way.
CLIPPED = re.compile(r"\n… \[\d+ chars truncated\]\Z")
# Seconds between the page's time for a message and the transcript's (about one in practice). A text said only farther
# away is another message (a "yes" from before a /clear), not this one: better "not found" than the wrong cut.
WINDOW = 120


def human_text(rec):
    """The text of a record that is a message you typed, else None (tool results, subagent and system prompts).
    The format is undocumented: anything of an unexpected shape is not a message of yours (never an error)."""
    if rec.get("type") != "user" or rec.get("isSidechain") or rec.get("isMeta") or rec.get("toolUseResult") is not None:
        return None
    origin = rec.get("origin")
    if origin is not None and not (isinstance(origin, dict) and origin.get("kind") in (None, "human")):
        return None
    m = rec.get("message")
    c = m.get("content") if isinstance(m, dict) else None
    if isinstance(c, list):
        if any(not isinstance(b, dict) or b.get("type") not in ("text", "image") for b in c):
            return None   # a tool_result (or anything unknown) is not a message of yours
        c = "".join(b["text"] for b in c if b["type"] == "text" and isinstance(b.get("text"), str))
    return c if isinstance(c, str) else None


def when(rec):
    try:
        return datetime.datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, AttributeError, OverflowError, OSError):
        return None


def scan(path):
    """[(line number, text, time, uuid)] of the messages you typed, read line by line: only those are kept in memory, not the
    (possibly huge) conversation. Lines that aren't JSON objects are skipped, never guessed."""
    if os.path.getsize(path) > MAX_BYTES:
        raise ValueError("this conversation is too large to rewind")
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            t = human_text(rec) if isinstance(rec, dict) else None
            if t is not None:
                out.append((n, t, when(rec), rec.get("uuid") if isinstance(rec.get("uuid"), str) else None))
    return out


def find(msgs, prompt, ts):
    """Line number of your message with this text nearest in time to ts (and within WINDOW of it), or None. A prompt
    the event log cut short (it ends with CLIPPED) matches the messages that start with what is left of it. A record
    with no time can't be told apart: it is taken, behind any that has one."""
    clipped = CLIPPED.search(prompt)
    want = (prompt[:clipped.start()] if clipped else prompt).strip()
    best = None
    for n, t, at, *_ in msgs:
        if not (t.strip().startswith(want) if clipped else t.strip() == want):
            continue
        d = WINDOW if at is None else abs(at - ts)
        if d > WINDOW:
            continue
        if best is None or d < best[0]:
            best = (d, n)
    return best and best[1]


def counts(rec):
    """Whether Store.create would count this record as a message: it only lists (so only resumes) a conversation that
    has one of yours, and not a `<command-name>`-style wrapper, a meta record or a tool result."""
    t = (human_text(rec) or "").strip()
    return bool(t) and not t.startswith("<")


class Changed(Exception):
    """The conversation no longer holds the message that was found in it."""


def cut(src, n, sid, out, uid=None):
    """Write the lines of `src` before the message to the open file `out` as the new conversation `sid`, one line at a
    time. The message is the record whose uuid is `uid`: the file is read a second time, and Claude may have rewritten
    it since scan (a compaction), so a line number could by now be another record. Without a uuid (an older format)
    it is line n. Raises Changed when the uuid is no longer there. Returns whether a message of yours was written
    (False: nothing to rewind to, and Store.create would refuse it)."""
    kept = found = False
    with open(src, encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f):
            if uid is None and i >= n:
                found = True
                break
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if uid is not None and rec.get("uuid") == uid:
                found = True
                break
            for k in ("sessionId", "session_id"):   # (Claude writes both, on messages, attachments and system records)
                if rec.get(k):
                    rec[k] = sid
            kept = kept or counts(rec)
            # ASCII-escaped: a lone surrogate (\ud83d, from text cut mid-emoji) parses fine but can't be written as UTF-8
            out.write(json.dumps(rec) + "\n")
    if not found:
        raise Changed()
    return kept


def setup(grovy):
    @grovy.route("POST", "fork")
    def fork(request):
        b = request.body or {}
        session, prompt, ts = b.get("session"), b.get("prompt"), b.get("ts")
        # (ts finite: JSON's NaN makes every distance compare false, so the two-minute window would let anything in)
        if (not isinstance(session, str) or not isinstance(prompt, str) or type(ts) not in (int, float)
                or not math.isfinite(ts)):
            return 400, {"error": "session, prompt and ts are needed"}
        conv = grovy.conversation(session)
        if not conv:
            return 409, {"error": "no saved conversation to rewind: Claude hasn't replied in this session yet, "
                                  "or the session has ended"}
        try:
            msgs = scan(conv["path"])
        except (OSError, ValueError) as e:
            return 409, {"error": f"can't read the conversation: {e}"}
        n = find(msgs, prompt, ts)
        uid = next((m[3] for m in msgs if m[0] == n), None)
        if n is None:
            return 404, {"error": "that message isn't in the saved conversation (a compacted or cleared one, "
                                  "or a /command?)"}
        sid = str(uuid.uuid4())
        dst = os.path.join(os.path.dirname(conv["path"]), sid + ".jsonl")
        started = False
        try:
            try:
                with open(os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
                    kept = cut(conv["path"], n, sid, f, uid)   # private, like Claude's own transcripts
            except Changed:
                return 409, {"error": "the conversation changed while it was being copied (compacted?): try again"}
            except OSError as e:   # (only the copying, reading the original included: not an OSError from starting)
                return 500, {"error": f"can't copy the conversation: {e}"}
            if not kept:
                return 409, {"error": "nothing comes before that message: start a new session instead"}
            stem = session[:26] + "-rw"
            for k in range(1, 100):   # (-rw99 still fits a name's 32 characters; a start that failed keeps its name too)
                name = stem + (str(k) if k > 1 else "")
                code, msg = grovy.start_session(name, conv["cwd"], resume=sid, like=session)
                if code != 409 or not str(msg).startswith(f"the name {name} is taken"):   # (not any 409 that mentions it)
                    break
            started = code == 200
        finally:
            if not started:   # no session came of it (or something raised): leave no stray conversation behind
                try:
                    os.unlink(dst)
                except OSError:
                    pass
        if not started:
            return code, {"error": msg}
        # the whole message (the page's copy may be cut short); a lone surrogate (text cut mid-emoji) can't go in the answer
        text = next(m[1] for m in msgs if m[0] == n)
        return {"name": name, "text": text.encode("utf-8", "replace").decode("utf-8")}
