"""grovy's own commands and domain types, defined on a Registry (grovylib/registry.py).

Phase 1's slice (docs/commands.md, "Migration"): sessions and pages. Each command wraps the same Store method the
older HTTP route and socket message call, so the two paths can't drift apart while both exist. Phase 2 adds the
asks (`ask.list`, `ask.answer`): user_only, so only you answer them.
"""
import difflib

from . import core, registry
from .registry import CmdError, unwrap

SESSION = {"$ref": "grovy:session"}
PAGE = {"$ref": "grovy:page"}


def _resolve_session(value, call, path):
    """A session's name, `self` (the session the call came from), or an old name a renamed session still reports."""
    if value == "self":
        if not call.caller.self_name:
            raise CmdError("invalid", f"{path or 'session'}: 'self' only means something inside a grovy session")
        value = call.caller.self_name
    if ":" in value:
        raise CmdError("unavailable", f"{value}: commands on other machines aren't supported yet (use the older "
                                      "command, e.g. grovy ls / grovy kill)")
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


def _complete_session(prefix, call):
    with call.store.lock:
        names = sorted(call.store.sessions)
    return ["self"] * bool(call.caller.self_name and "self".startswith(prefix)) + [n for n in names if n.startswith(prefix)]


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


# ------------------------------------------------------------------ commands
def session_list(call):
    return call.store.list_sessions()


def session_get(call):
    d = call.store.detail(call.args["session"])
    if d is None:
        raise CmdError("not_found", f"no session {call.args['session']!r}")
    if not (call.caller.is_user or (call.caller.principal == "session" and call.caller.session == call.args["session"])):
        # Another session (or a caller that can't be tied to one) gets what the older socket gave it, the summary,
        # never this session's events (tool inputs, prompts), pending permissions or queued prompts. You and the
        # session itself get the full view.
        d = {"session": d["session"], "now": d["now"], "pages": d["pages"], "limited": True}
    for p in (d.get("pages") or {}).values():
        p["shared"] = bool(p.pop("share", None))
    return d


def session_stop(call):
    return {"session": call.args["session"], "status": unwrap(*call.store.kill(call.args["session"]))}


def session_resume(call):
    return {"session": call.args["session"], "status": unwrap(*call.store.resume(call.args["session"]))}


def session_rename(call):
    unwrap(*call.store.rename(call.args["session"], call.args["name"]))
    return {"session": call.args["name"], "was": call.args["session"]}


def page_list(call):
    return [public_page(p) for p in call.store.list_pages(call.args.get("session"))]


def page_get(call):
    with call.store.lock:
        p = call.store.pages.get(call.args["page"])
        p = dict(p) if p else None
    if p is None:
        raise CmdError("not_found", "no such page")
    return public_page(p)


def page_new(call):
    a = call.args
    return public_page(unwrap(*call.store.publish_page(a["session"], a["name"], a.get("title"), a["html"])))


def page_remove(call):
    with call.store.lock:
        session = (call.store.pages.get(call.args["page"]) or {}).get("session")
    unwrap(*call.store.delete_page(call.args["page"]))
    return {"page": call.args["page"], "session": session, "status": "removed"}


def ask_list(call):
    return call.store.asks()


def ask_answer(call):
    a = call.args
    return {"ask": a["ask"], "status": unwrap(*call.store.ask_answer(a["ask"], a["decision"]))}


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


def build(reg):
    """Define grovy's own domain types and commands on `reg`."""
    reg.type("grovy:session", {"type": "string", "maxLength": 64}, _resolve_session, _complete_session,
             doc="a session's name, or self (the session you are in)")
    reg.type("grovy:page", {"type": "string", "maxLength": 200}, _resolve_page,
             doc="a page's id, SESSION/NAME, or (inside a session) the name it was published under",
             grant_names=_page_grant_names)
    one = lambda extra=None, req=("session",): {  # noqa: E731
        "type": "object", "required": list(req),
        "properties": {"session": dict(SESSION, description="the session"), **(extra or {})}}

    reg.define("session.list", session_list, read=True, columns=["name", "state", "cwd"],
               doc="This machine's sessions: name, state, folder, and what the phone shows for each.")
    reg.define("session.get", session_get, one(), read=True,
               doc="One session in detail: its state and pages, and from the phone its recent events, pending "
                   "permissions, queued prompts and side questions.")
    reg.define("session.stop", session_stop, one(), destructive=True,
               doc="Stop a session: Claude exits; the conversation can be resumed later (session.resume).")
    reg.define("session.resume", session_resume, one(),
               doc="Start a stopped session's Claude again, in the same conversation.")
    reg.define("session.rename", session_rename,
               one({"name": {"type": "string", "maxLength": 64, "description": "the new name"}}, ("session", "name")),
               doc="Rename a session (live or stopped); everything grovy keeps for it follows.")
    reg.define("page.list", page_list, {"type": "object", "properties": {
                   "session": dict(SESSION, description="only this session's pages")}},
               read=True, columns=["id", "session", "name", "title", "version"],
               doc="Pages Claude published, newest first.")
    reg.define("page.get", page_get, {"type": "object", "required": ["page"], "properties": {"page": PAGE}},
               read=True, doc="One page's details (not its HTML).")
    reg.define("page.new", page_new, {"type": "object", "required": ["session", "name", "html"], "properties": {
                   "session": dict(SESSION, description="the session it belongs to"),
                   "name": {"type": "string", "maxLength": 64,
                            "description": "letters, digits, '.', '-', '_'; the same name makes a new version"},
                   "title": {"type": "string", "maxLength": 200},
                   "html": {"type": "string", "description": "a self-contained HTML page"}}},
               positional=["session", "name"], files=["html"],
               doc="Publish an HTML page for the phone (a new version if the name exists). Only the user can share it.")
    reg.define("page.remove", page_remove, {"type": "object", "required": ["page"], "properties": {"page": PAGE}},
               destructive=True, doc="Delete a published page.")
    reg.define("ask.list", ask_list, read=True, user_only=True, columns=["id", "who", "command", "why"],
               doc="Calls waiting for your OK (a grant said ask): who asks, the command and its arguments.")
    reg.define("ask.answer", ask_answer, {"type": "object", "required": ["ask", "decision"], "properties": {
                   "ask": {"type": "string", "maxLength": 64, "description": "the ask's id (ask.list)"},
                   "decision": {"enum": ["allow", "deny"], "description": "allow runs that one call; deny refuses it"}}},
               user_only=True, doc="Allow or refuse one call waiting for your OK. It covers that call only.")
    reg.define("command.list", command_list, {"type": "object", "properties": {
                   "noun": {"type": "string", "maxLength": 64, "description": "only commands on this noun"}}},
               read=True, columns=["name", "doc"], positional=["noun"],
               doc="The commands this grovy offers.")
    reg.define("command.get", command_get, {"type": "object", "required": ["name"], "properties": {
                   "name": {"type": "string", "maxLength": 128}}},
               read=True, doc="One command's description and argument schema.")
    return reg


def new_registry():
    return build(registry.Registry())
