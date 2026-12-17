"""A turn's steps, read live from Claude Code's own transcript: what Claude writes between tool calls, and the calls.

Hooks carry only the final answer (Stop.last_assistant_message). The rest of a turn is in the conversation's JSONL
(`transcript_path` in every hook payload), where Claude Code appends one record per finished content block. From
UserPromptSubmit to Stop, s["tx"] = {"path", "off", "n", "more", "skip", "open"} follows that file: `read_steps` reads
the new complete lines and records each `text` / `tool_use` block of the main conversation as a `Step` event. Thinking
and subagents (their own files) are left out. Tool results are not steps, but they end the tool call they answer:
`open` holds the calls written and not yet answered (what is running now). Unknown content is skipped, never guessed.
"""
import json
import os
import sys
from datetime import datetime

from . import core

STEP_TEXT = 4000      # characters kept per text block
TURN_STEPS = 100      # steps of a turn shown: the latest ones. Older ones stay in the log but leave the views
TOOL_FULL = 4000      # characters of a running call's whole input sent to the page
MAX_OPEN = 20         # calls tracked as running at once (parallel calls); the oldest is forgotten beyond that
READ_MAX = 4 << 20    # bytes read per call (a longer line, e.g. a huge Write, is skipped whole)


def tool_full(name, inp):
    """A call's whole input as text, cut at TOOL_FULL: (text, its full length if it was cut else 0)."""
    if not isinstance(inp, dict):
        return "", 0
    if name == "Bash" and isinstance(inp.get("command"), str):
        text = inp["command"]
    else:
        text = "\n".join(f"{k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)}"
                         for k, v in inp.items())
    return (text[:TOOL_FULL], len(text)) if len(text) > TOOL_FULL else (text, 0)


def _when(r):
    """When a record was written (epoch seconds), or now if it carries no readable timestamp."""
    try:
        return min(datetime.fromisoformat(r["timestamp"]).timestamp(), core.now())
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return core.now()


def parse(line):
    """One JSONL line: (steps, ops). steps: [{"kind": "text", "text"} | {"kind": "tool", "tool", "arg"}]. ops, in order:
    ("open", {id, tool, arg, since, full, cut}; read_steps keeps full and cut in memory) for a tool call written, ("close", id) for its result, ("close", None)
    for a user record that holds no result (a new prompt or an interrupt: nothing written before it is still running)."""
    try:
        r = json.loads(line)
    except ValueError:
        return [], []
    if not isinstance(r, dict) or r.get("isSidechain") or r.get("type") not in ("assistant", "user"):
        return [], []
    msg = r.get("message") if isinstance(r.get("message"), dict) else {}
    content = msg.get("content")
    if r["type"] == "user":
        if r.get("isMeta"):   # text Claude Code injects (a skill's body, a caveat): it is not a prompt, and answers no call
            return [], []
        res = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] if isinstance(content, list) else []
        # (a result with no readable id closes nothing: None below means "everything", a prompt or an interrupt)
        return [], [("close", b["tool_use_id"]) for b in res if isinstance(b.get("tool_use_id"), str)] if res else [("close", None)]
    steps, ops = [], []
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
            steps.append({"kind": "text", "text": core.clip(b["text"].strip(), STEP_TEXT)})
        elif b.get("type") == "tool_use":
            sm = core.tool_summary(b.get("name"), b.get("input"))
            steps.append({"kind": "tool", **sm})
            if isinstance(b.get("id"), str):
                full, cut = tool_full(b.get("name"), b.get("input"))
                ops.append(("open", {"id": b["id"], **sm, "since": _when(r), "full": full, "cut": cut}))
    return steps, ops


def turn_end(r):
    """Does this event end a turn's steps? Stop, StopFailure, an `Interrupted` (■ on the phone: Esc emits no Stop, and the
    next prompt's steps count from 0 in `tx`), and a SessionStart that starts a conversation: an automatic compaction
    (`source` compact) goes on in the same turn, and so does the transcript read (`tx`) that counts them."""
    t = r.get("type")
    return t in ("Stop", "StopFailure", "Interrupted") or t == "SessionStart" and (r.get("data") or {}).get("source") != "compact"


def window(events, keep=None, after=0):
    """`events` (oldest first) without each turn's older steps: only the latest `keep` (TURN_STEPS) Step events of a turn
    stay. The event log is never rewritten: this is the view's bound. `after`: `events` stop in the middle of a turn whose
    latest `after` steps come later (history() pages back from there): they use up that much of the last turn's `keep`."""
    keep = TURN_STEPS if keep is None else keep   # (read now, like read_steps does: not frozen at import)
    drop, run = set(), []
    for r in events:
        if r.get("type") == "Step":
            run.append(r["id"])
        elif turn_end(r):
            drop.update(run[:max(len(run) - keep, 0)])
            run = []
    drop.update(run[:max(len(run) - max(keep - after, 0), 0)])
    return [r for r in events if r.get("id") not in drop] if drop else events


def trim(q):
    """`window`, applied in place to a session's deque of events."""
    w = window(list(q))
    if len(w) != len(q):
        q.clear()
        q.extend(w)


def running(tx, full=None):
    """The tool calls written and not yet answered, oldest first: [{id, tool, arg, since}]. `full` ({id: (text, cut)},
    kept in memory only: a command can hold a secret, and state.json is rewritten every poll) adds full and cut."""
    out = [{**o, **({"full": full[o["id"]][0], "cut": full[o["id"]][1]} if full and o.get("id") in full else {})}
           for o in ((tx or {}).get("open") or {}).values() if isinstance(o, dict)]
    return sorted(out, key=lambda o: o.get("since") or 0)


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0   # not written yet (a new conversation): everything in it will be new


def _path(payload):
    p = payload.get("transcript_path")
    return p if isinstance(p, str) and os.path.isabs(p) else None


class Steps:
    """Live steps of the current turn: part of Store."""

    def _steps_begin(self, s, payload):
        """UserPromptSubmit (under the lock). Text typed while Claude works fires it mid-turn: the turn goes on."""
        path, tx = _path(payload), s.get("tx")
        if not path:
            s.pop("tx", None)
            return
        if tx and tx.get("path") == path:   # still exact: nothing in between was missed or will be repeated
            if s.get("state") != "working":
                tx["n"], tx["more"], tx["open"] = 0, 0, {}
            return
        s["tx"] = {"path": path, "off": _size(path), "n": 0, "more": 0, "skip": False, "open": {}}

    def _steps_follow(self, s, payload):
        """Any hook of the main conversation: /clear or a resume can move it to another file mid-turn. The new
        file starts being read where it ends now, so nothing already shown is shown again."""
        path, tx = _path(payload), s.get("tx")
        if tx and path and tx.get("path") != path:
            s["tx"] = {**tx, "path": path, "off": _size(path), "skip": False, "open": {}}   # (calls in the old file: unknown now)

    def _steps_end(self, s, data=None):
        tx = s.pop("tx", None)
        self._full.pop(s.get("name"), None)   # no call runs after a turn: its inputs (a command can hold a secret) go too
        if tx and tx.get("more") and data is not None:
            data["steps_more"] = tx["more"]

    def read_steps(self, name):
        """Record the steps written since the last read. Safe to call from any thread, at any time."""
        with self.lock:
            s = self.sessions.get(name)
            tx = s and s.get("tx")
            if not tx or s.get("state") == "exited":
                return 0
            path, off, skip = tx["path"], tx["off"], tx.get("skip")
        try:
            with open(path, "rb") as f:
                f.seek(0, 2)
                if f.tell() <= off:
                    return 0
                f.seek(off)
                chunk = f.read(READ_MAX)
        except OSError:
            return 0
        end = chunk.rfind(b"\n") + 1
        if not end:   # no complete line yet; or one line longer than READ_MAX: drop it to its end
            if len(chunk) < READ_MAX:
                return 0
            end, skip_next = len(chunk), True
        else:
            skip_next = False
        lines = chunk[:end].split(b"\n")
        if skip:
            lines = lines[1:]   # the rest of a line that was too long
        parsed = [parse(line) for line in lines if line.strip()]
        found = [b for steps, _ in parsed for b in steps]
        ops = [op for _, o in parsed for op in o]
        with self.lock:
            if s.get("tx") is not tx or tx["off"] != off:   # another reader got there first, or the turn ended
                return 0
            tx["off"], tx["skip"] = off + end, skip_next
            before = set(tx.get("open") or {})
            fulls = self._full.setdefault(name, {})
            for kind, v in ops:
                if kind == "open":
                    o = tx.setdefault("open", {})
                    fulls[v["id"]] = (v.pop("full"), v.pop("cut"))
                    o[v["id"]] = v
                    while len(o) > MAX_OPEN:
                        del o[min(o, key=lambda k: o[k].get("since") or 0)]
                elif v is None:
                    tx["open"] = {}
                else:
                    (tx.get("open") or {}).pop(v, None)
            for b in found:
                tx["n"] += 1
                if tx["n"] > TURN_STEPS:   # the oldest step leaves the view: `more` counts those
                    tx["more"] = tx.get("more", 0) + 1
                q = self.events.get(name)
                if q is not None and len(q) == q.maxlen:   # a full deque would drop the conversation's oldest event for this
                    trim(q)                                # step: the turn's own older steps go first (a long read, a restart)
                self._record(name, "Step", b, s.get("claude_session_id"))
            if tx.get("more") and found:
                trim(self.events.get(name))
            for k in [k for k in fulls if k not in (tx.get("open") or {})]:
                del fulls[k]
            changed = bool(found) or before != set(tx.get("open") or {})
            self._save_state()
        if changed:
            self.publish(name)
        return len(found)

    def tail_steps(self):
        """The daemon's tailer, about once a second: every session in a turn."""
        with self.lock:
            names = [n for n, s in self.sessions.items() if s.get("tx")]
        for name in names:
            try:
                self.read_steps(name)
            except Exception as e:   # one bad file must not stop the others
                print(f"grovyd: reading {name}'s transcript: {e}", file=sys.stderr)
