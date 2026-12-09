"""grovy's own commands and domain types, defined on a Registry (grovylib/registry.py).

Phase 1's slice (docs/commands.md, "Migration"): sessions and pages. Each command wraps the same Store method the
older HTTP route and socket message call, so the two paths can't drift apart while both exist. Phase 2 adds the
asks (`ask.list`, `ask.answer`): user_only, so only you answer them.
"""
import collections
import difflib
import os
import re
import threading
import time

from . import core, fns, manage, objects, registry, search, states
from .registry import CmdError, unwrap

SESSION = {"$ref": "grovy:session"}
# Commands whose session may be another machine's (MACHINE:NAME): what they do happens here, on this daemon (a pin is
# kept where the list is shown). Any other command naming one runs on that machine (grovylib/peercmds.py).
PEER_OK = {"session.set"}
PAGE = {"$ref": "grovy:page"}
STREAM = {"$ref": "grovy:stream"}
PROMISE = {"$ref": "grovy:promise"}
VERSION = {"type": "string", "maxLength": 40,
           "description": "only if it hasn't changed since this version (the `at` a read returned): else conflict"}


def _resolve_session(value, call, path):
    """A session's name, `self` (the session the call came from), or an old name a renamed session still reports."""
    if value == "self" and not call.caller.self_name:
        with call.store.lock:   # a caller outside any session (the phone): a session that is really named "self"
            if call.store._canon("self") in call.store.sessions:
                return call.store._canon("self")
    if value == "self":
        if not call.caller.self_name:
            raise CmdError("invalid", f"{path or 'session'}: 'self' only means something inside a grovy session")
        value = call.caller.self_name
    if ":" in value and call.name in PEER_OK:
        machine = value.partition(":")[0]
        with call.store.lock:
            if value in call.store.pins:   # pinned already: always reachable (to unpin one whose machine has gone)
                return value
        if not manage.pin_name_ok(value):
            raise CmdError("invalid", f"{path or 'session'}: {value!r} isn't a session name")
        if machine not in ((call.store.peers.peers if call.store.peers else None) or {}):
            raise CmdError("not_found", f"no machine named {machine!r} (see `grovy peer ls`)")
        return value
    if ":" in value:   # (a configured machine's is forwarded before it gets here: peercmds.route)
        raise CmdError("unavailable", f"{value}: no machine named {value.partition(':')[0]!r} here (grovy peer ls), "
                                      "or this way of asking doesn't reach other machines (use the command)")
    if not core.valid_name(value):
        raise CmdError("invalid", f"{path or 'session'}: {value!r} isn't a session name")
    store = call.store
    with store.lock:
        name = store._canon(value)
        known = name in store.sessions
        names = list(store.sessions)
    if not known:
        near = difflib.get_close_matches(value, names, n=3, cutoff=0.5)
        raise CmdError("not_found", f"no session {value!r}" + (": did you mean " + ", ".join(near) + "?" if near else ""),
                       {"near": near} if near else None)
    return name


def _session_ident(store, name):
    """A session's stable id: its sessions.json entry's `created` (None when it has none; raises if unreadable)."""
    from . import sessions
    reg = sessions.registry()
    e = reg.get(sessions.canonical_name(reg, name))
    return e.get("created") if isinstance(e, dict) else None


def _complete_session(prefix, call):
    from . import peercmds
    with call.store.lock:
        names = sorted(call.store.sessions)
    return ["self"] * bool(call.caller.self_name and "self".startswith(prefix)) + [n for n in names if n.startswith(prefix)] \
        + peercmds.listed_names(call.store, prefix, call.caller)   # other machines' (pc:NAME): the user's lists


def _complete_page(prefix, call):
    """SESSION/NAME for each page (what a person recognises; the resolver takes it as well as the id)."""
    with call.store.lock:
        names = sorted({f"{p['session']}/{p['name']}" for p in call.store.pages.values()})
    return [n for n in names if n.startswith(prefix)]


def _resolve_page(value, call, path):
    """A page's id, SESSION/NAME, or (inside a session) the NAME it was published under there."""
    store = call.store
    if core.ID_RE.fullmatch(value):
        with store.lock:
            if value in store.pages:
                return value
        raise CmdError("not_found", f"no page {value!r}")
    session, _, name = value.rpartition("/")
    if not session:
        if not call.caller.self_name:
            raise CmdError("invalid", f"{path or 'page'}: a page id, or SESSION/NAME")
        session = call.caller.self_name
    session = _resolve_session(session, call, path)
    with store.lock:
        pid = next((k for k, p in store.pages.items() if p["session"] == session and p["name"] == name), None)
    if pid is None:
        raise CmdError("not_found", f"no page {name!r} in session {session!r}")
    return pid


def _resolve_stream(value, call, path):
    if not core.ID_RE.fullmatch(value):
        raise CmdError("invalid", f"{path or 'stream'}: a stream's id (32 hex digits)")
    with call.store.objects.cond:
        if value not in call.store.objects.streams:
            raise CmdError("not_found", f"no stream {value} (it may have expired or been removed)")
    return value


def _resolve_promise(value, call, path):
    if not core.ID_RE.fullmatch(value):
        raise CmdError("invalid", f"{path or 'promise'}: a promise's id (32 hex digits)")
    with call.store.objects.cond:
        if value not in call.store.objects.promises:
            raise CmdError("not_found", f"no promise {value} (it may have expired or been removed)")
    return value


def _resolve_path(value, call, path):
    """A file path, canonical (~ expanded, realpath) before any grant or ask sees it; relative to where a CLI call
    ran. Everything that decides on a path sees this one value, and the command acts on it."""
    if value.startswith("~"):
        value = os.path.expanduser(value)
    if not os.path.isabs(value):
        if not call.caller.cwd or not os.path.isabs(call.caller.cwd):
            raise CmdError("invalid", f"{path or 'path'}: an absolute path")
        value = os.path.join(call.caller.cwd, value)
    return os.path.realpath(value)


def _resolve_entry(value, call, path):
    """A directory entry itself, not what it points to (grovy:entry: what rename and remove act on, like mv and rm):
    ~ expanded, relative to where a CLI call ran, its folder made canonical (realpath) and its last part kept as
    given, so a symlink names the link. Trailing slashes are dropped (`link/` is the link too); a last part of `.` or
    `..` is refused (it would name a whole folder by where you stand); `/` is itself. Grants see this value."""
    return canonical_entry(value, call.caller.cwd, path)


def canonical_entry(value, cwd=None, path=None):
    """grovy:entry's resolution without a call (the REPL shows what a destructive line names with it)."""
    if "\0" in value:
        raise CmdError("invalid", f"{path or 'path'}: a path can't hold a NUL")
    if value.startswith("~"):
        value = os.path.expanduser(value)
    if not os.path.isabs(value):
        if not cwd or not os.path.isabs(cwd):
            raise CmdError("invalid", f"{path or 'path'}: an absolute path")
        value = os.path.join(cwd, value)
    value = value.rstrip("/") or "/"
    folder, name = os.path.split(value)
    if name in (".", ".."):   # `files remove ..` from p/q would remove p: say the folder's own path instead
        raise CmdError("invalid", f"{path or 'path'}: ends in {name}: give the folder's own path")
    if not name:
        return "/"
    return os.path.join(os.path.realpath(folder), name)


def _entry_ident(store, value):
    """What an entry is now (device, inode, type, change time; None: nothing there): an ask's OK to rename or remove
    it covers that one, never a file put in its place or changed since it was shown."""
    try:
        st = os.lstat(value)
    except FileNotFoundError:
        return None
    return f"{st.st_dev}:{st.st_ino}:{st.st_mode}:{st.st_ctime_ns}"


def _page_grant_names(pid, call):
    """A grant may name a page by SESSION/NAME (page.remove(self/*)) as well as by id."""
    with call.store.lock:
        p = call.store.pages.get(pid)
        return [f"{p['session']}/{p['name']}"] if p else []


def public_page(p):
    """A page as callers see it: whether it is shared, never its share link's secret (only the phone shares)."""
    p = dict(p)
    p["shared"] = bool(p.pop("share", None))
    return p


# What `where` / `sort_by` get (twig at the boundary, grovylib/fns.py): one item of the list. A session's summary
# has more fields than these (open: a field it lacks is an error when the function runs); a page's is exact.
SESSION_ITEM = {"type": "object", "additionalProperties": True, "properties": {
    "name": {"type": "string"}, "state": {"enum": sorted(states.STATE_RANK)}, "cwd": {"type": ["string", "null"]},
    "activity": {"type": ["string", "null"]}, "last_event": {"type": ["number", "null"]},
    "last_error": {"type": ["string", "null"]}, "background": {"type": "integer"},
    "pending_permissions": {"type": "integer"}, "queued_prompts": {"type": "integer"},
    "accepts_input": {"type": "boolean"}, "at": {"type": "string"}, "goal": True, "tasks": {"type": "array"}, "repo": True, "issue": True,
    "meta": {"type": ["object", "null"], "properties": {
        "model": {"type": ["string", "null"]}, "effort": {"type": ["string", "null"]}, "fast": {"type": "boolean"},
        "context": {"type": ["integer", "null"]}}}}}
PAGE_ITEM = {"type": "object", "additionalProperties": False, "properties": {
    "id": {"type": "string"}, "session": {"type": "string"}, "name": {"type": "string"},
    "title": {"type": "string"}, "version": {"type": "integer"}, "updated": {"type": "number"},
    "size": {"type": "integer"}, "shared": {"type": "boolean"}, "at": {"type": "string"}}}


def _where_args(item, what):
    return {"where": fns.fn_schema(item, doc=f"only the {what} for which this twig gives true, e.g. "
                                            + ("'_.state == \"idle\"'" if what == "sessions" else "'_.session == \"t1\"'")),
            "sort_by": fns.fn_schema(item, doc="order by this twig's value (all numbers or all strings), e.g. "
                                               "'-_.updated'")}


def _filtered(call, items, label):
    """The command's list, through its `where` and `sort_by` (evaluated here: never under Store.lock)."""
    a = call.args
    if a.get("where") is None and a.get("sort_by") is None:
        return items
    try:
        return fns.apply_list(items, a.get("where"), a.get("sort_by"), label, who=fns.budget_key(call.caller))
    except fns.BudgetError as e:
        raise CmdError("unavailable", f"{call.name}: {e}")
    except ValueError as e:
        raise CmdError("invalid", f"{call.name}: {e}")


# ------------------------------------------------------------------ commands
def session_list(call):
    st = call.store
    st._warm_repos()
    with st.lock:   # each session's `at` in the same critical section as its summary
        out = [dict(x, at=st.objects.version_of("session:" + x["name"])) for x in st.list_sessions(warm=False)]
    return _filtered(call, out, lambda s: s.get("name"))


def session_get(call):
    st = call.store
    st._warm_repos()
    with st.lock:   # its `at` in the same critical section as what it describes
        d = st.detail(call.args["session"], warm=False)
        if d is not None:
            d["at"] = st.objects.version_of("session:" + call.args["session"])
    if d is None:
        raise CmdError("not_found", f"no session {call.args['session']!r}")
    sees = _sees_all_of(call.caller)   # (a rule sees what its creator sees)
    if not (sees is True or sees == call.args["session"]):
        # Another session (or a caller that can't be tied to one) gets what the older socket gave it, the summary,
        # never this session's events (tool inputs, prompts), pending permissions or queued prompts. You and the
        # session itself get the full view.
        d = {"session": d["session"], "now": d["now"], "pages": d["pages"], "limited": True, "at": d["at"]}
    for p in (d.get("pages") or {}).values():
        p["shared"] = bool(p.pop("share", None))
    return d


def session_stop(call):
    return {"session": call.args["session"], "status": unwrap(*call.store.kill(
        call.args["session"], if_version=call.bound_version("session:" + call.args["session"])))}


def session_resume(call):
    if not call.caller.is_user:   # it would start Claude with flags this caller couldn't give it
        from . import routecmds, sessions
        reg = sessions.registry()
        if not routecmds.stored_args_ok((reg.get(call.args["session"]) or {}).get("args")):
            raise CmdError("denied", f"session.resume: {call.args['session']} starts with claude flags only you give: "
                                     "resume it from the phone"
                                     + routecmds.terminal_how(call.caller, routecmds.TERMINAL_ARGS))
    fresh = call.args.get("fresh") is True
    return {"session": call.args["session"], "status": unwrap(*(call.store.resume(call.args["session"], fresh=True)
                                                                if fresh else call.store.resume(call.args["session"])))}


def session_rename(call):
    if not call.caller.is_user and call.args["name"] != call.args["session"]:
        from . import routecmds   # a name grants.json has rules of its own for is yours to give
        routecmds.section_free(call.args["name"], "session.rename")
    unwrap(*call.store.rename(call.args["session"], call.args["name"],
                              if_version=call.bound_version("session:" + call.args["session"])))
    return {"session": call.args["name"], "was": call.args["session"]}


def session_set(call):
    a = call.args
    with call.store.lock:
        already = a["session"] in call.store.pins
    if a.get("pinned") and ":" in a["session"] and not already:   # another machine's: one it lists (unpinning: any)
        machine = a["session"].partition(":")[0]
        listed = {x.get("name") for x in call.store.peers.peers[machine].listed()}
        if a["session"] not in listed:
            raise CmdError("not_found", f"{machine} lists no session {a['session'].partition(':')[2]!r}")
    if "pinned" in a:
        try:
            call.store.set_pinned(a["session"], a["pinned"])
        except manage.PinsFull as e:
            raise CmdError("conflict", str(e))
    with call.store.lock:
        return {"session": a["session"], "pinned": a["session"] in call.store.pins}


def session_remove(call):
    return {"session": call.args["session"], "status": unwrap(*call.store.forget(
        call.args["session"], if_version=call.bound_version("session:" + call.args["session"])))}


def page_list(call):
    st = call.store
    with st.lock:   # each page's `at` read in the same critical section as the page itself
        out = [dict(public_page(p), at=st.objects.version_of("page:" + p["id"]))
               for p in st.list_pages(call.args.get("session"))]
    return _filtered(call, out, lambda p: f"{p.get('session')}/{p.get('name')}")


def page_get(call):
    st = call.store
    with st.lock:
        p = st.pages.get(call.args["page"])
        p = dict(p, at=st.objects.version_of("page:" + p["id"])) if p else None
    if p is None:
        raise CmdError("not_found", "no such page")
    return public_page(p)


def page_new(call):
    a = call.args
    return public_page(unwrap(*call.store.publish_page(a["session"], a["name"], a.get("title"), a["html"],
                                                      a.get("if_version"))))


def page_remove(call):
    with call.store.lock:
        session = (call.store.pages.get(call.args["page"]) or {}).get("session")
    unwrap(*call.store.delete_page(call.args["page"], if_version=[call.args.get("if_version"),
                                                                  call.bound_version("page:" + call.args["page"])]))
    return {"page": call.args["page"], "session": session, "status": "removed"}


def _bytes(a, what=("data", "text")):
    """The bytes in a command's `data` (base64) or `text` argument, if any."""
    if "data" in a and "text" in a:
        raise CmdError("invalid", "data or text, not both")
    if "data" in a:
        return objects.unb64(a["data"])
    return a["text"].encode("utf-8", "surrogateescape") if "text" in a else b""


def stream_new(call):
    a = call.args
    if "path" in a and ("data" in a or "text" in a or a.get("open")):
        raise CmdError("invalid", "a path stream is that file, as it is now: no data, text or open")
    if ("offset" in a or "length" in a) and "path" not in a:
        raise CmdError("invalid", "offset and length are a part of a file (path)")
    if "identity" in a and "path" not in a:
        raise CmdError("invalid", "identity is a file's (path)")
    span = None
    if "path" in a and ("offset" in a or "length" in a):
        span = (a.get("offset", 0), a.get("length", 1 << 62))
    ident = a.get("identity")
    if ident is not None:
        ident = tuple(ident[k] for k in ("dev", "ino", "size", "mtime_ns", "ctime_ns"))
    sid, writer = call.store.objects.stream_new(
        call.caller, "stream.new", call.resources, name=a.get("name"), ctype=a.get("type"), data=_bytes(a),
        open_=a.get("open", False), path=a.get("path"), ttl=a.get("ttl"), span=span, identity=ident)
    return dict(call.store.objects.get(sid)["value"], stream={"$stream": sid}, id=sid, writer=writer)


def stream_get(call):
    a = call.args
    got = call.store.objects.stream_read(a["stream"], a.get("from", 0), a.get("max", objects.READ_MAX),
                                         a.get("wait", 0))
    got["data"] = objects.b64(got["data"])
    return got


def promise_get(call):
    return call.store.objects.promise_get(call.args["promise"], call.args.get("wait", 0))


def stream_send(call):
    a = call.args
    return call.store.objects.stream_send(a["writer"], _bytes(a), a.get("at"))


def stream_finish(call):
    return call.store.objects.stream_finish(call.args["writer"], call.args.get("error"))


def stream_remove(call):
    a = call.args
    if ("writer" in a) == ("stream" in a):
        raise CmdError("invalid", "writer (the stream's writer) or stream (its id: yours alone), one of them")
    if "stream" in a:
        call.store.objects.stream_remove_id(a["stream"])
    else:
        call.store.objects.stream_remove(a["writer"])
    return {"status": "removed"}


def stream_list(call):
    return call.store.objects.stream_list()


def ask_list(call):
    return call.store.asks()


def ask_answer(call):
    a = call.args
    return {"ask": a["ask"], "status": unwrap(*call.store.ask_answer(a["ask"], a["decision"]))}


def _sees_all_of(caller):
    """True: the caller sees everything (you, or a rule you made); else the one session whose details it may see
    (its own; a rule's creator's), or None."""
    c = caller.creator if caller.rule is not None else caller
    if c is None:
        return None
    if c.is_user:
        return True
    return c.session if c.principal == "session" else None


def notification_list(call):
    a = call.args
    try:
        got = call.store.notifications.read(a.get("from"), a.get("max", 100))
    except LookupError as e:
        raise CmdError("gone", f"notifications before {e.args[0]} are no longer kept: read from there",
                       {"earliest": e.args[0]})
    sees = _sees_all_of(call.caller)
    if sees is not True:   # another session's notification: that it happened, not what it said (as session.get)
        got["records"] = [r if sees is not None and r.get("session") == sees else   # (None: no session's is yours)
                          dict({k: v for k, v in r.items() if k != "text"}, limited=True)
                          for r in got["records"]]
    return got


# notification.new, for each caller other than you: a burst of NOTE_BURST, then one every NOTE_EVERY seconds, and at
# most NOTE_HOUR an hour ("failed" buzzes the phone). Shared per principal: every local program is one caller (a new
# connection is no fresh allowance), and a rule is charged both on its own and on its creator's (a session's own
# calls and all its rules share that one; your rules share one of theirs): making more rules buys no more.
NOTE_BURST, NOTE_EVERY, NOTE_HOUR = 3, 60.0, 30
_notes, _notes_lock = {}, threading.Lock()   # key -> [tokens, last refill, deque of send times this hour]
# Out of a notification's text: control characters (new lines too: one line, so it can't fake another) and the
# invisible and bidirectional formatting ones (it can't reorder what the phone shows).
NOTE_STRIP = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")


def _note_key(caller):
    if caller.rule is not None:
        return ("rule", caller.rule)
    if caller.principal == "local":
        return ("local",)
    return (caller.principal, caller.session)


def _note_keys(caller):
    """The buckets a call is charged to: its own, and for a rule its creator's (a rule of a rule: theirs)."""
    keys, c = [_note_key(caller)], caller
    while c.rule is not None:
        c = c.creator
        if c is None:
            break
        keys.append(("rules-of", "user") if c.is_user else _note_key(c))
    return keys


def _note_room(caller):
    now, keys = time.monotonic(), _note_keys(caller)
    with _notes_lock:
        for k in [k for k, b in _notes.items() if not b[2] or now - b[2][-1] > 3600]:   # idle: as good as new
            if k not in keys:
                del _notes[k]
        bs = []
        for key in keys:
            b = _notes.setdefault(key, [float(NOTE_BURST), now, collections.deque()])
            b[0] = min(float(NOTE_BURST), b[0] + (now - b[1]) / NOTE_EVERY)
            b[1] = now
            while b[2] and now - b[2][0] > 3600:
                b[2].popleft()
            bs.append(b)
        if any(b[0] < 1 or len(b[2]) >= NOTE_HOUR for b in bs):
            raise CmdError("unavailable", f"notification.new: {caller.describe()} may send {NOTE_BURST} at once, then one "
                                          f"a minute, at most {NOTE_HOUR} an hour"
                                          + (" (with every other rule its creator made)" if len(bs) > 1 else "")
                                          + ": try again later")
        for b in bs:
            b[0] -= 1
            b[2].append(now)


def notification_new(call):
    """A notification: the phone, push and the notifier get it like grovy's, as a record."""
    a, caller = call.args, call.caller
    c = caller
    while c.rule is not None and c.creator is not None:   # a rule's is filed under its creator's session
        c = c.creator
    text = " ".join(NOTE_STRIP.sub(" ", a["text"]).split())
    if not text:
        raise CmdError("invalid", "text: something to say")
    if not caller.is_user:
        _note_room(caller)
        text = f"{caller.describe()}: {text}"   # who says it, always: never grovy's own words
    session = c.session if c.principal == "session" else None
    n = call.store._notify(session or "", a["kind"], text)   # ("": no session's)
    return {"n": n, "session": session, "kind": a["kind"], "text": text[:300]}


def command_list(call):
    out = []
    for name in call.store.registry.names():
        c = call.store.registry.get(name)
        if c and (call.args.get("noun") is None or name.split(".")[0] == call.args["noun"]):
            out.append({"name": name, "doc": c.doc.split("\n")[0], "read": c.read, "destructive": c.destructive,
                        "user_only": c.user_only})
    return out


def command_get(call):
    d = call.store.registry.describe(call.args["name"])
    if d is None:
        near = call.store.registry.near(call.args["name"])
        raise CmdError("not_found", f"no command {call.args['name']!r}" +
                       (": did you mean " + ", ".join(near) + "?" if near else ""), {"near": near} if near else None)
    return d


def plugin_list(call):
    p = call.store.plugins
    if p is None:
        raise CmdError("unavailable", "plugins are still loading (or off: GROVY_PLUGINS=0): try again in a moment")
    return p.listing()


def build(reg):
    """Define grovy's own domain types and commands on `reg`."""
    reg.type("grovy:session", {"type": "string", "maxLength": 64}, _resolve_session, _complete_session,
             doc="a session's name, or self (the session you are in)", version_key="session:{}")
    reg.types["grovy:session"].ident = _session_ident
    reg.type("grovy:page", {"type": "string", "maxLength": 200}, _resolve_page, _complete_page,
             doc="a page's id, SESSION/NAME, or (inside a session) the name it was published under",
             grant_names=_page_grant_names, version_key="page:{}")
    reg.type("grovy:stream", {"type": "string", "maxLength": 32}, _resolve_stream,
             doc="a stream's id (the $stream of a handle)")
    reg.type("grovy:promise", {"type": "string", "maxLength": 32}, _resolve_promise,
             doc="a promise's id (the $promise of a handle)")
    reg.type("grovy:path", {"type": "string", "maxLength": 4096}, _resolve_path,
             doc="a file's path: absolute (from the phone), or relative to where a CLI call runs; made canonical")
    reg.type("grovy:entry", {"type": "string", "maxLength": 4096}, _resolve_entry,
             doc="a file, folder or link itself: a path whose folder is made canonical and whose last part is kept "
                 "(a symlink names the link, not its target)", version_key="entry:{}")
    reg.types["grovy:entry"].ident = _entry_ident
    one = lambda extra=None, req=("session",): {  # noqa: E731
        "type": "object", "required": list(req),
        "properties": {"session": dict(SESSION, description="the session"), **(extra or {})}}

    reg.define("session.list", session_list, {"type": "object", "properties": _where_args(SESSION_ITEM, "sessions")},
               read=True, columns=["name", "state", "cwd"],
               depends=["session"], caller_independent=True, search=search.SESSIONS,
               doc="This machine's sessions: name, state, folder, and what the phone shows for each.")
    reg.define("session.get", session_get, one(), read=True, depends=["session:{session}"], volatile=["now"],
               doc="One session in detail: its state and pages, and from the phone its recent events, pending "
                   "permissions, queued prompts and side questions.")
    reg.define("session.stop", session_stop, one(), destructive=True,
               doc="Stop a session: Claude exits; the conversation can be resumed later (session.resume).")
    reg.define("session.resume", session_resume, one({"fresh": {"type": "boolean", "default": False,
                                                             "description": "a new conversation instead"}}),
               doc="Start a stopped session's Claude again, in the same conversation (or, with fresh, a new one).")
    reg.define("session.rename", session_rename,
               one({"name": {"type": "string", "maxLength": 64, "description": "the new name"}}, ("session", "name")),
               doc="Rename a session (live or stopped); everything grovy keeps for it follows.")
    reg.define("session.set", session_set,
               one({"pinned": {"type": "boolean", "description": "kept at the top of the session list"}}),
               doc="Change how grovy shows a session: pinned keeps it at the top of the list (every device). Only "
                   "the fields given change. Another machine's session (MACHINE:NAME) can be pinned here too.")
    reg.define("session.remove", session_remove, one(), destructive=True,
               doc="Remove an ended session from the list; its conversation stays resumable (grovy new --resume). "
                   "A running one must be stopped first (session.stop).")
    reg.define("page.list", page_list, {"type": "object", "properties": {
                   "session": dict(SESSION, description="only this session's pages"), **_where_args(PAGE_ITEM, "pages")}},
               read=True, columns=["id", "session", "name", "title", "version"], depends=["page"],
               caller_independent=True, search=search.PAGES,
               doc="Pages Claude published, newest first.")
    reg.define("page.get", page_get, {"type": "object", "required": ["page"], "properties": {"page": PAGE}},
               read=True, depends=["page"], caller_independent=True,
               doc="One page's details (not its HTML), and `at`: its version, for page.new's if_version.")
    reg.define("page.new", page_new, {"type": "object", "required": ["session", "name", "html"], "properties": {
                   "session": dict(SESSION, description="the session it belongs to"),
                   "name": {"type": "string", "maxLength": 64,
                            "description": "letters, digits, '.', '-', '_'; the same name makes a new version"},
                   "title": {"type": "string", "maxLength": 200},
                   "html": {"type": "string", "description": "a self-contained HTML page"},
                   "if_version": VERSION}},
               positional=["session", "name"], files=["html"],
               doc="Publish an HTML page for the phone (a new version if the name exists). Only the user can share it.")
    reg.define("page.remove", page_remove, {"type": "object", "required": ["page"], "properties": {
                   "page": PAGE, "if_version": VERSION}},
               destructive=True, doc="Delete a published page.")
    data = {"type": "string", "maxLength": 16 << 20, "description": "bytes, base64"}
    text = {"type": "string", "maxLength": 12 << 20, "description": "text (stored as UTF-8)"}
    writer = {"type": "string", "maxLength": 32, "description": "the stream's writer (stream.new gave it)"}
    reg.define("stream.new", stream_new, {"type": "object", "properties": {
                   "name": {"type": "string", "maxLength": 200, "description": "its file name, for a download"},
                   "type": {"type": "string", "maxLength": 100, "description": "its media type"},
                   "data": data, "text": text,
                   "path": {"$ref": "grovy:path", "description": "a file to serve as it is now (not copied): its "
                            "original bytes or nothing; a later change makes reads fail with conflict"},
                   "offset": {"type": "integer", "minimum": 0, "description": "with path: only the file's bytes from "
                              "this offset (cut at its end)"},
                   "length": {"type": "integer", "minimum": 0, "description": "with path: at most this many of its "
                              "bytes"},
                   "identity": {"type": "object", "additionalProperties": False,
                                "required": ["dev", "ino", "size", "mtime_ns", "ctime_ns"],
                                "properties": {k: {"type": "integer", "minimum": 0}
                                               for k in ("dev", "ino", "size", "mtime_ns", "ctime_ns")},
                                "description": "with path: the file as you saw it (its stat): another file there "
                                               "now, or this one changed, is a conflict (an offset you computed "
                                               "from it stays right)"},
                   "open": {"type": "boolean", "default": False,
                            "description": "stays open for stream.send until stream.finish"},
                   "ttl": {"type": "number", "minimum": 1, "maximum": objects.TTL_MAX,
                           "description": f"seconds it is kept after its last change (default {objects.TTL})"}}},
               columns=["id", "state", "size", "name"], handles=True,
               doc="A stream of bytes: from data or text, a file on disk (path), or open, written with stream.send. "
                   "Gives its id (the handle to pass on) and its writer (keep that).")
    reg.define("stream.get", stream_get, {"type": "object", "required": ["stream"], "properties": {
                   "stream": STREAM,
                   "from": {"type": "integer", "minimum": 0, "default": 0, "description": "offset to read from"},
                   "max": {"type": "integer", "minimum": 1, "maximum": objects.READ_MAX, "default": objects.READ_MAX},
                   "wait": {"type": "number", "minimum": 0, "maximum": 3600, "default": 0,
                            "description": "seconds to wait for more when an open stream has nothing past from"}}},
               read=True, depends=["stream:{stream}"], caller_independent=True,
               doc="Read a stream from an offset: data (base64), next (the offset to read from next), its state "
                   "(open, closed, failed) and size. Before what it still keeps: gone, with the earliest offset.")
    reg.define("promise.get", promise_get, {"type": "object", "required": ["promise"], "properties": {
                   "promise": PROMISE,
                   "wait": {"type": "number", "minimum": 0, "maximum": 3600, "default": 0,
                            "description": "seconds to wait for it to settle (still pending after: pending)"}}},
               read=True, depends=["promise:{promise}"], caller_independent=True, positional=["promise"],
               doc="A promise's state: pending, resolved (with its value) or rejected (with its error). With wait, "
                   "once it settles (or the wait is over).")
    reg.define("stream.send", stream_send, {"type": "object", "required": ["writer"], "properties": {
                   "writer": writer, "data": data, "text": text,
                   "at": {"type": "integer", "minimum": 0,
                          "description": "the size you think it has (resuming): else conflict with the real one"}}},
               doc="Append to an open stream, with its writer.")
    reg.define("stream.finish", stream_finish, {"type": "object", "required": ["writer"], "properties": {
                   "writer": writer,
                   "error": {"type": "string", "maxLength": 2000, "description": "it failed: why"}}},
               doc="End an open stream: closed, or failed with an error.")
    reg.define("stream.remove", stream_remove, {"type": "object", "properties": {
                   "writer": writer,
                   "stream": {"type": "string", "maxLength": 32, "description": "its id instead (yours alone)"}}},
               destructive=True, user_only_args=["stream"],
               doc="Remove a stream now, with its writer (or, yours alone, by its id: stream.list): every copy of its "
                   "id stops working.")
    reg.define("stream.list", stream_list, read=True, user_only=True, depends=["streams"],
               columns=["id", "who", "state", "size", "disk", "name"],
               doc="Every stream grovy keeps: who made it, its state, size and bytes on disk, when it expires. "
                   "Remove one with stream.remove --stream ID.")
    reg.define("notification.list", notification_list, {"type": "object", "properties": {
                   "from": {"type": "integer", "minimum": 1,
                            "description": "the first record's number (next, from the last read); omitted: the latest"},
                   "max": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100}}},
               read=True, depends=["notification"], columns=["n", "session", "kind", "text"],
               doc="Notifications (needs you, finished, failed) as numbered records: read from `from`, then from "
                   "`next`; watch it to hear of more. Another session's come without their text.")
    reg.define("notification.new", notification_new, {"type": "object", "required": ["text"], "properties": {
                   "text": {"type": "string", "maxLength": 300, "description": "what to say"},
                   "kind": {"enum": ["done", "error"], "default": "done",
                            "description": "done (it finished, or just news) or error (something failed)"}}},
               positional=["text"], columns=["n", "kind", "text"],
               doc="Send a notification (to the phone, push, the notifier, and notification.list), e.g. a rule's "
                   "action, on one line. Anyone's but yours says who sent it. A caller other than you: "
                   f"{NOTE_BURST} at once, then one a minute, at most {NOTE_HOUR} an hour.")
    reg.define("ask.list", ask_list, read=True, user_only=True, depends=["ask"],
               columns=["id", "who", "command", "why"],
               doc="Calls waiting for your OK (a grant said ask): who asks, the command and its arguments.")
    reg.define("ask.answer", ask_answer, {"type": "object", "required": ["ask", "decision"], "properties": {
                   "ask": {"type": "string", "maxLength": 64, "description": "the ask's id (ask.list)"},
                   "decision": {"enum": ["allow", "deny"], "description": "allow runs that one call; deny refuses it"}}},
               user_only=True, doc="Allow or refuse one call waiting for your OK. It covers that call only.")
    reg.define("command.list", command_list, {"type": "object", "properties": {
                   "noun": {"type": "string", "maxLength": 64, "description": "only commands on this noun"}}},
               read=True, columns=["name", "doc"], positional=["noun"], caller_independent=True, depends=["command"],
               search=search.COMMANDS,
               doc="The commands this grovy offers.")
    reg.define("command.get", command_get, {"type": "object", "required": ["name"], "properties": {
                   "name": {"type": "string", "maxLength": 128}}},
               read=True, caller_independent=True, depends=["command"],
               doc="One command's description and argument schema.")
    reg.define("plugin.list", plugin_list, read=True, columns=["name", "state", "commands", "warnings"],
               caller_independent=True, depends=["plugin", "command"],
               doc="The daemon plugins: loaded ones with their commands and any warnings (a verb outside grovy's "
                   "list), and the ones that failed to load, with why.")
    from . import machinecmds   # (machine.*: grovylib/machinecmds.py)
    machinecmds.define(reg)
    from . import rules   # (rule.*: grovylib/rules.py)
    rules.define(reg)
    from . import widgets   # (widget.*: grovylib/widgets.py)
    widgets.define(reg)
    from . import routecmds   # (phase 7: what the older routes do: prompt.*, permission.*, session.new, ...)
    routecmds.define(reg)
    search.define(reg)   # (search.find and session.history.find: grovylib/search.py)
    return reg


def new_registry():
    return build(registry.Registry())
