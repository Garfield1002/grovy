"""Unread: which sessions have news you haven't looked at (the Unread extension, on by default).

A session becomes unread when it enters idle (from working: a turn finished), needs_input, error or exited, and
stays so until a page that has it open and visible says it saw it. Local and other machines' (`pc:NAME`) sessions
alike: this runs on the hub, the machine whose page you use, and one file here holds the marks for every device.
It is an overlay: the session's real state is never touched.

Routes: GET list -> {"unread": {session: when}}; POST seen {name, upto}: the page showed `name` having read what
happened up to `upto` (a `when` it got from list; a newer event stays unread). The field is `name`, not `session`,
because a `pc:NAME` in `session` would send the call to that machine's plugin.
"""
import json
import os
import threading
import time

KEEP_DAYS, KEEP_MAX = 30, 500   # marks of sessions that were removed meanwhile are dropped after this long / past this many
ATTENTION = ("needs_input", "error", "exited")


def news(old, new):
    """Whether a session going from `old` to `new` has something to look at."""
    return old != new and (new in ATTENTION or (new == "idle" and old == "working"))


def prune(marks, now):
    keep = {s: t for s, t in marks.items() if now - t < KEEP_DAYS * 86400}
    return dict(sorted(keep.items(), key=lambda kv: kv[1])[-KEEP_MAX:])


def setup(grovy):
    path = os.path.join(grovy.data_dir(), "unread.json")
    lock = threading.Lock()
    try:
        with open(path) as f:
            marks = {k: v for k, v in json.load(f).items() if isinstance(k, str) and isinstance(v, (int, float))}
    except (OSError, ValueError, AttributeError):
        marks = {}   # first run (or a damaged file): every session starts read

    def save():   # under lock
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(marks, f)
        os.replace(tmp, path)

    @grovy.on("state")
    def state(session, old, new):
        if not news(old, new) or not grovy.extension_on("unread"):
            return
        with lock:
            now = time.time()
            marks[session] = now
            kept = prune(marks, now)
            marks.clear()
            marks.update(kept)
            save()
        grovy.publish()   # the pages ask again

    @grovy.route("GET", "list")
    def get(request):
        with lock:
            return {"unread": dict(marks) if grovy.extension_on("unread") else {}}

    @grovy.route("POST", "seen")
    def seen(request):
        name, upto = (request.body or {}).get("name"), (request.body or {}).get("upto")
        if not isinstance(name, str) or not isinstance(upto, (int, float)) or isinstance(upto, bool):
            return 400, {"error": "name (a session) and upto (a number) are needed"}
        with lock:
            if name in marks and marks[name] <= upto:
                del marks[name]
                save()
                changed = True
            else:
                changed = False
        if changed:
            grovy.publish()
        return {"ok": True}
