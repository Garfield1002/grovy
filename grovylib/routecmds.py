"""Phase 7's commands for what the older HTTP routes do (docs/commands.md, "Migration" 7): prompts, permissions,
starting and updating sessions, ⚙ settings, projects, issues, the report, grovy itself.

Each wraps the very Store method (or helper) its older route calls, so the two can't drift apart; the routes stay.
Who may run what follows one rule (DESIGN.md → "Commands"): what is a consent or a decision of yours (answering a
permission, "type anyway", trusting a folder, merging an issue into your branch, the login link, restarting grovy,
the phone's own settings) is `user_only` (only the phone runs it); the rest is for anyone the grants allow.
"""
import os
import re

from . import appearance, claude, core, newproject, projects, update
from . import registry
from .registry import CmdError, unwrap

SESSION = {"$ref": "grovy:session"}
ISSUE = {"$ref": "grovy:session", "description": "the issue (its session's name)"}
TEXT = lambda n, d: {"type": "string", "maxLength": n, "description": d}  # noqa: E731


def _obj(props, required=()):
    return {"type": "object", "required": list(required), "properties": props}


def _err(code, res):
    """A route's {"error": ...} answer (code, dict) as a CmdError, or its body."""
    if code == 200:
        return res
    msg = res.get("error") if isinstance(res, dict) else res
    return unwrap(code, msg if isinstance(msg, str) else str(msg))


def _sees(call, session):
    """The full view of `session` (its events, permissions, prompts): you, or the session itself (a rule: its
    creator's)."""
    from .corecmds import _sees_all_of
    sees = _sees_all_of(call.caller)
    return sees is True or sees == session


# ------------------------------------------------------------------ prompts
def prompt_send(call):
    a = call.args
    if a.get("force") and not call.caller.is_user:   # "type anyway" is a consent: yours, at the moment you give it
        raise CmdError("denied", "prompt.send force (type anyway) is yours alone: it can only be given on the phone")
    return unwrap(*call.store.enqueue(a["session"], a["text"], a.get("force") is True,
                                      sender=None if call.caller.is_user else call.caller.describe()))


def prompt_cancel(call):
    return {"prompt": call.args["prompt"], "status": unwrap(*call.store.cancel_prompt(call.args["prompt"]))}


def prompt_side_send(call):
    return unwrap(*call.store.ask_side(call.args["session"], call.args["question"]))


# ------------------------------------------------------------------ sessions
# claude's own arguments anyone but you may give session.new (flag -> what its value must match). Anything else (a
# permission mode, --settings, --add-dir, --resume, ...) would hand the new session more than its starter has, or
# another conversation: the phone's, or `grovy new` with grovyd stopped.
CLAUDE_ARGS_OK = {"--model": claude.MODEL_RE, "--effort": re.compile(r"[a-z]{1,16}")}


# How a terminal (a local caller: not you) gets what session.new/resume refused it, said with the refusal.
TERMINAL_ARGS = (" (from a terminal: start it on the phone — \"Ask before running tools\" is --permission-mode "
                 "default — or stop grovyd first: grovy new and grovy resume then start the session themselves)")
TERMINAL_FOLDER = (" (from a terminal: cd into that folder and run grovy new NAME . there, as where you run grovy counts "
                   "as yours; or run claude there once and accept its trust question)")


def terminal_how(caller, how):
    """`how` when `caller` is a terminal (a local process on the shared socket), else ""."""
    return how if caller is not None and caller.principal == "local" and caller.rule is None else ""


def _claude_args_ok(args, caller=None):
    i = 0
    while i < len(args):
        k, eq, v = args[i].partition("=")
        if k not in CLAUDE_ARGS_OK:
            raise CmdError("denied", f"session.new: claude's {k!r} is yours alone (from the phone); a session or a "
                                     f"terminal may give only {', '.join(CLAUDE_ARGS_OK)}"
                                     + terminal_how(caller, TERMINAL_ARGS))
        if not eq:
            i += 1
            v = args[i] if i < len(args) else ""
        if not CLAUDE_ARGS_OK[k].fullmatch(v):
            raise CmdError("invalid", f"session.new: {k} {v!r}: not a value it takes")
        i += 1


def stored_args_ok(args):
    """Whether a session's remembered claude arguments (sessions.json `args`, what resume and Update start it with)
    are ones anyone may give (CLAUDE_ARGS_OK, and the New session sheet's `--permission-mode default`, which only
    asks more): else starting it again is yours alone (it would run flags its caller couldn't set)."""
    args = list(args or [])
    while "--permission-mode" in args:
        i = args.index("--permission-mode")
        if args[i + 1:i + 2] != ["default"]:
            return False
        del args[i:i + 2]
    try:
        _claude_args_ok(args)
    except CmdError:
        return False
    return True


def section_free(name, what):
    """For a caller other than you: refuse a session name grants.json has a section for (it would get what you
    granted that name), and refuse when grants.json can't be read (fail closed)."""
    from . import grants
    try:
        taken = grants.raw_sections()
    except grants.GrantsError as e:
        raise CmdError("denied", f"{what}: no new name is given out: " + grants.unreadable(e))
    if name in taken:
        raise CmdError("denied", f"{what}: grants.json has rules of their own for {name!r}: only you give that name")


def _starter(call):
    return call.caller.creator if call.caller.rule is not None else call.caller


def _starter_folder(call):
    """The folder a caller other than you works in: the one grovy started a session in (sessions.json, never the cwd
    its hooks report since, nor what it says), a rule's creator's, else where the CLI ran (a local caller)."""
    c = _starter(call)
    if c is not None and c.principal == "session":
        from . import sessions
        reg = sessions.registry()
        return (reg.get(sessions.canonical_name(reg, c.session)) or {}).get("cwd")
    return c.cwd if c is not None else None


def session_new(call):
    a, st, you = call.args, call.store, call.caller.is_user
    # canonical already (grovy:path: ~, relative to where a CLI call ran, .., symlinks): what grants and an ask saw
    path = a["path"]
    trusted = path in st.lifecycle.trusted_projects()   # (realpaths)
    if not trusted and you:
        # the phone can't answer Claude's trust question (and the New session sheet only lists trusted folders)
        raise CmdError("invalid", "pick one of the listed folders (a folder Claude already trusts)")
    if not trusted:
        trusted = projects.folder_trusted(path)
    from . import grants
    g = a.get("grants")
    if g is not None:
        try:
            grants.parse(g, "grants")
        except grants.GrantsError as e:
            raise CmdError("invalid", f"grants: {e}")
    reuse, starter = False, None
    if not you:   # a session, a rule, a program on this computer: never more than it has itself
        if a.get("resume") is not None or a.get("fork"):
            raise CmdError("denied", "session.new: resuming a past conversation is yours alone (from the phone)")
        _claude_args_ok(a.get("args") or [], call.caller)
        if g is not None and (g.get("defaults") is True or (g.get("allow") and g.get("defaults") is not False)):
            raise CmdError("denied", "session.new grants: only ask and deny (and allow with \"defaults\": false): "
                                     "a session's own grants only narrow, they never allow more")
        base = _starter_folder(call)
        real_base = os.path.realpath(base) if isinstance(base, str) and os.path.isabs(base) else None
        if real_base in ("/", os.path.realpath(os.path.expanduser("~"))):
            real_base = None   # a session started at / or in your home folder: "inside it" would be anything
        if not trusted and not (real_base and (path == real_base or path.startswith(real_base + "/"))):
            raise CmdError("denied", f"session.new: {path} is neither a folder Claude trusts nor inside the starter's "
                                     "own folder (the one it was started in, never / or your home folder)"
                                     + terminal_how(call.caller, TERMINAL_FOLDER))
        section_free(a["name"], "session.new")
        from . import sessions
        reg = sessions.registry()
        old = reg.get(a["name"])
        if old is not None:   # a stopped session's name: only one nothing else hangs on, and with flags anyone may give
            if not stored_args_ok(old.get("args")):
                raise CmdError("denied", f"session.new: {a['name']} was started with claude flags only you give: "
                                         "only you reuse its name" + terminal_how(
                                             call.caller, f" (from a terminal: pick another name, or grovy forget {a['name']} first)"))
            with st.lock:
                held = [w for w, on in (("an issue", a["name"] in st.issues), ("a pin", a["name"] in st.pins)) if on]
            if st.rules is not None and any(r.get("creator", {}).get("session") == a["name"]
                                            for r in st.rules.list(registry.Caller.user())):
                held.append("rules")
            if held:
                raise CmdError("denied", f"session.new: {a['name']} has {' and '.join(held)}: only you reuse its name")
        prev = (old or {}).get("grants")
        mine, section = None, []
        c = _starter(call)
        if c is not None and c.principal == "session":   # its own grants and grants.json's for it go with the child
            from .registry import _own_grants
            mine, names = _own_grants(c.session)
            try:
                per = grants.raw_sections()
            except grants.GrantsError as e:
                raise CmdError("denied", "session.new: " + grants.unreadable(e))
            section = [per[n] for n in dict.fromkeys(names) if n in per]
            # who started it, by its stable id (sessions.json `created`): it may act on this one without asking
            # (grants.OTHER_SESSION), while it is still that session
            reg = sessions.registry()
            cname = sessions.canonical_name(reg, c.session)
            created = (reg.get(cname) or {}).get("created")
            if created is not None:
                # and whether it may run in a container: what it starts is held to that too (registry.contained),
                # even once it is gone
                why = registry.contained(c)
                starter = {"session": cname, "created": created, "contained": why or False}
        if g is not None and c is not None and c.principal == "session":
            # written by a session, not by you: narrows like any layer, never an explicit allow of a full-power
            # command (grants.own_sets); a session's own `by_session` is overwritten, never trusted
            g = dict(g, by_session=c.session)
        g = grants.layers(mine, section, prev, g)
        reuse = True
    unwrap(*st.create(a["name"], path, a.get("ask"), a.get("resume"), a.get("fork") is True, a.get("model"),
                      extra_args=a.get("args"), grants=g, any_folder=not you, reuse=reuse, starter=starter))
    return {"session": a["name"], "path": path, "status": "started", "trusted": bool(trusted)}


def session_restart(call):
    a = call.args
    if a.get("force") and not call.caller.is_user:   # "update anyway" is your second tap on the phone
        raise CmdError("denied", "session.restart force (update anyway) is yours alone: it can only be given on the phone")
    return {"session": a["session"], "status": unwrap(*call.store.restart(a["session"], force=a.get("force") is True))}


def session_cancel(call):
    return {"session": call.args["session"], "status": unwrap(*call.store.interrupt(call.args["session"]))}


def session_history_get(call):
    a = call.args
    if not _sees(call, a["session"]):
        raise CmdError("denied", "a session's history is shown to you and to that session only")
    q = (a.get("q") or "").strip()[:200]
    if not q and a.get("before") is None:
        raise CmdError("invalid", "before (an event id) or q (text to search for)")
    return {"events": call.store.history(a["session"], before=a.get("before"), q=q or None)}


# ------------------------------------------------------------------ permissions
def permission_list(call):
    got = call.store.permissions()
    from .corecmds import _sees_all_of
    sees = _sees_all_of(call.caller)
    return got if sees is True else [p for p in got if p.get("session") == sees and sees is not None]


def permission_answer(call):
    a = call.args
    return {"permission": a["permission"], "status": unwrap(*call.store.decide(a["permission"], a["decision"],
                                                                                 a.get("answers")))}


# ------------------------------------------------------------------ ⚙ settings
def model_get(call):
    return claude.model_info()


def model_set(call):
    try:
        return _err(*claude.set_default_model(call.args.get("model")))
    finally:
        call.store.objects.invalidate("model")   # (model.get's watchers)


def theme_get(call):
    return {"theme": appearance.current_theme(), "themes": appearance.themes()}


def theme_set(call):
    try:
        return _err(*appearance.set_theme(call.args.get("theme")))
    finally:
        call.store.objects.invalidate("appearance")   # (theme.get's and extension.list's watchers)


def extension_list(call):
    return [{"name": n, "on": False} for n in appearance.extensions_off()]


def extension_set(call):
    try:
        return _err(*appearance.set_extension(call.args["name"], call.args["on"]))
    finally:
        call.store.objects.invalidate("appearance")


# ------------------------------------------------------------------ projects
def projects_listing(store, only_main=False):
    """Trusted folders, each with a rough "last worked on" time; only_main: a worktree is left out when its main
    checkout is listed too (else it is the only way in). The GET /api/projects route and project.list."""
    trusted = store.lifecycle.trusted_projects()
    have = {os.path.realpath(p) for p in trusted}
    return [{"path": p, "recent": projects.project_mtime(p)} for p in trusted
            if not (only_main and projects.main_of_worktree(p) in have)]


def project_list(call):
    return projects_listing(call.store, call.args.get("main") is True)


def project_conversation_list(call):
    return unwrap(*call.store.conversations(call.args["path"]))


def project_new(call):
    a = call.args
    res = _err(*call.store.new_project(a["kind"], a.get("name"), a.get("url")))
    return dict(res, dir=newproject.projects_dir()) if isinstance(res, dict) else res


def project_start(call):
    a = call.args
    return _err(*call.store.start_project(a["path"], a["token"], a.get("text") or "", a.get("ask"), a.get("trust")))


def project_remove(call):
    a = call.args
    return {"path": a["path"], "message": _err(*call.store.discard_project(a["path"], a["token"]))}


# ------------------------------------------------------------------ issues
def issue_get(call):
    if not _sees(call, call.args["issue"]):
        raise CmdError("denied", "an issue's status is shown to you and to its own session only")
    return _err(*call.store.issue_status(call.args["issue"]))


def issue_new(call):
    a = call.args
    return _err(*call.store.create_issue(a["path"], a["text"], a.get("ask")))


def issue_finish(call):
    return _err(*call.store.finish_issue(call.args["issue"], call.args["tip"]))


def issue_set(call):
    if call.args.get("rebase") is not True:
        raise CmdError("invalid", "issue.set: nothing to change (rebase: true)")
    return _err(*call.store.rebase_issue(call.args["issue"]))


def issue_remove(call):
    return _err(*call.store.discard_issue(call.args["issue"]))


# ------------------------------------------------------------------ grovy itself
def grovy_report_new(call):
    a = call.args
    return _err(*call.store.report_grovy_issue(a["note"], a.get("context") or "", a.get("ask")))


def grovy_restart(call):
    fn = getattr(call.store, "restart_daemon", None)
    if fn is None:
        raise CmdError("unavailable", "this grovyd can't restart itself (not started by grovy serve)")
    return _err(*fn())


def grovy_update_get(call):
    if call.args.get("check"):
        if not call.caller.is_user:
            raise CmdError("denied", "grovy.update.get check (asking GitHub now) is the phone's: without it, the "
                                     "daily check's answer")
        update.check_for_update(force=True)
    return update.update_status()


def login_get(call):
    fn = getattr(call.store, "login_token", None)
    return {"token": (fn() if fn is not None else core.load_token()) or ""}


def _resolve_prompt(value, call, path):
    with call.store.lock:
        p = next((p for p in call.store.prompts if p["id"] == value), None)
    if p is None:
        raise CmdError("not_found", f"no queued prompt {value!r}")
    return value


def _prompt_session(value, call):
    """A prompt names its session too: grants and asks see it (prompt.cancel(self))."""
    with call.store.lock:
        p = next((p for p in call.store.prompts if p["id"] == value), None)
    return [("grovy:session", p["session"])] if p else []


def define(reg):
    """Define these commands on `reg` (called by corecmds.build)."""
    reg.type("grovy:prompt", {"type": "string", "maxLength": 64}, _resolve_prompt,
             doc="a queued prompt's id (session.get lists them)")
    reg.types["grovy:prompt"].also = _prompt_session
    one = lambda extra=None, req=("session",): _obj(  # noqa: E731
        dict({"session": dict(SESSION, description="the session")}, **(extra or {})), req)
    reg.define("prompt.send", prompt_send, one({
                   "text": TEXT(100_000, "what to type, as if you typed it on the phone"),
                   "force": {"type": "boolean", "default": False,
                             "description": "type it now although grovy can't confirm Claude is ready (yours alone)"}},
                   ("session", "text")),
               user_only_args=["force"],
               doc="Send a message to a session's Claude: typed once a hook confirms Claude is ready, else queued "
                   "(prompt.cancel takes it back while queued). Leading ! and most built-in / commands are refused.")
    reg.define("prompt.cancel", prompt_cancel, _obj({"prompt": {"$ref": "grovy:prompt", "description": "the queued "
                                                                 "prompt's id"}}, ["prompt"]),
               doc="Take back a queued message that hasn't been typed yet.")
    reg.define("prompt.side.send", prompt_side_send, one({"question": TEXT(4000, "the question")}, ("session", "question")),
               doc="Ask a side question about a session's conversation (grovy's /btw): answered by a separate, "
                   "read-only Claude, shown on the phone; the conversation itself doesn't see it.")
    reg.define("session.new", session_new, _obj({
                   "name": TEXT(32, "letters, digits, - and _"),
                   "path": {"$ref": "grovy:path", "description": "the folder (from the phone: one Claude already "
                            "trusts; from a terminal, relative to where it runs)"},
                   "ask": {"type": "boolean", "default": False, "description": "start in Claude's default permission "
                           "mode (asks before edits) instead of your settings' own"},
                   "resume": TEXT(64, "a past conversation's id in that folder (project.conversation.list)"),
                   "fork": {"type": "boolean", "default": False, "description": "with resume: a copy of it"},
                   "model": TEXT(100, "this session's model (default: ⚙ → Model)"),
                   "args": {"type": "array", "maxItems": 20, "items": TEXT(4096, "an argument"),
                            "description": "claude's own arguments (grovy new NAME PATH -- ARGS)"},
                   "grants": {"type": "object", "additionalProperties": True,
                              "description": "this session's own grants: {allow, ask, deny, defaults}"}},
                   ["name", "path"]),
               positional=["name", "path"],
               doc="Start Claude in a new session, in tmux. From the phone, only in a folder Claude already trusts; "
                   "from a terminal any folder (Claude asks its trust question there: grovy attach NAME).")
    reg.define("session.restart", session_restart, user_only_args=["force"], args=one({
                   "force": {"type": "boolean", "default": False,
                             "description": "even if Claude is busy: what is running is cut off"}}),
               doc="Update a session: Claude restarts with grovy's current settings and resumes the same "
                   "conversation. Refused (conflict) while anything could be cut off, unless force.")
    reg.define("session.cancel", session_cancel, one(),
               doc="Interrupt what Claude is doing (Esc), or dismiss a terminal dialog grovy can't answer. Never "
                   "into a pending permission or question. The session keeps running.")
    reg.define("session.history.get", session_history_get, one({
                   "before": {"type": "integer", "minimum": 0, "description": "events older than this id"},
                   "q": TEXT(200, "prompts and replies containing this text")}),
               read=True, depends=["session:{session}"],
               doc="A session's older events (before an id), or its prompts and replies matching q. Yours and the "
                   "session's own.")
    reg.define("permission.list", permission_list, read=True, depends=["session"],
               columns=["id", "session", "kind", "tool"],
               doc="Permission requests and questions waiting for an answer (a session sees its own).")
    reg.define("permission.answer", permission_answer, _obj({
                   "permission": TEXT(64, "the request's id (permission.list)"),
                   "decision": {"enum": ["allow", "deny", "answer"],
                                "description": "allow or deny a permission; answer (or deny to skip) a question"},
                   "answers": {"type": "object", "additionalProperties": True,
                               "description": "for answer: {question text: answer}"}}, ["permission", "decision"]),
               user_only=True, doc="Answer a permission request or a question. Yours alone: only the phone answers.")
    reg.define("model.get", model_get, read=True, caller_independent=True, depends=["model"],
               doc="The model new sessions start with (⚙ → Model; null: Claude Code's own choice), and the choices.")
    reg.define("model.set", model_set, _obj({"model": {"type": ["string", "null"], "maxLength": 100,
                                                       "description": "a model name, or null for Claude Code's own"}},
                                            ["model"]),
               user_only=True, doc="Set the model new sessions start with (⚙ → Model). Yours alone.")
    reg.define("theme.get", theme_get, read=True, caller_independent=True, depends=["appearance"],
               doc="The phone's theme (null: grovy's default look) and the themes there are.")
    reg.define("theme.set", theme_set, _obj({"theme": {"type": ["string", "null"], "maxLength": 32,
                                                       "description": "a theme's name, or null for the default"}},
                                            ["theme"]),
               user_only=True, doc="Set the phone's theme, for every device; it applies when a page next loads. "
                                   "Yours alone.")
    reg.define("extension.list", extension_list, read=True, caller_independent=True, depends=["appearance"],
               columns=["name", "on"],
               doc="The page extensions turned off in ⚙ → Extensions (which ones exist only the page knows).")
    reg.define("extension.set", extension_set, _obj({"name": TEXT(64, "the extension's name"),
                                                     "on": {"type": "boolean"}}, ["name", "on"]),
               user_only=True, doc="Turn a page extension on or off, for every device; it applies when a page next "
                                   "loads. Yours alone (an extension may be what shows you an ask).")
    reg.define("project.list", project_list, _obj({"main": {"type": "boolean", "default": False,
                                                            "description": "main checkouts only"}}),
               read=True, columns=["path"],
               doc="The folders Claude trusts, with when each was last worked on.")
    reg.define("project.conversation.list", project_conversation_list,
               _obj({"path": TEXT(4096, "one of project.list's folders")}, ["path"]), read=True, user_only=True,
               columns=["id", "title"],
               doc="Past conversations in a folder (to resume with session.new), each with where it is open now. "
                   "Yours alone.")
    reg.define("project.new", project_new, _obj({
                   "kind": {"enum": ["blank", "clone"]}, "name": TEXT(100, "the folder's name"),
                   "url": TEXT(2048, "for clone: the repository's URL")}, ["kind"]),
               user_only=True,
               doc="Make a project in the projects folder: a blank git repository or a clone. Gives a token for "
                   "project.start or project.remove. Yours alone (New project).")
    reg.define("project.start", project_start, _obj({
                   "path": TEXT(4096, "the folder project.new made"), "token": TEXT(64, "project.new's token"),
                   "text": TEXT(4000, "the first message"), "ask": {"type": "boolean", "default": False},
                   "trust": {"type": "boolean", "default": False,
                             "description": "a clone: you trust it (Claude's trust question is answered yes)"}},
                   ["path", "token"]),
               user_only=True, doc="Start the first session in a project project.new made. Yours alone: it answers "
                                   "Claude's trust question.")
    reg.define("project.remove", project_remove, _obj({
                   "path": TEXT(4096, "the folder project.new made"), "token": TEXT(64, "project.new's token")},
                   ["path", "token"]),
               user_only=True, destructive=True,
               doc="Delete a project project.new made that never got a session. Yours alone.")
    reg.define("issue.get", issue_get, _obj({"issue": ISSUE}, ["issue"]), read=True, depends=["session:{issue}"],
               doc="An issue's status: its branch and base, commits ahead and behind, uncommitted changes, the tip.")
    reg.define("issue.new", issue_new, _obj({
                   "path": TEXT(4096, "a trusted git repository's folder"), "text": TEXT(4000, "what to do"),
                   "ask": {"type": "boolean", "default": False}}, ["path", "text"]),
               user_only=True, positional=["path", "text"],
               doc="Start an issue: a session in a new worktree and branch, told what to do. Yours alone (git "
                   "runs in grovyd, outside Claude Code's prompts).")
    reg.define("issue.finish", issue_finish, _obj({"issue": ISSUE, "tip": TEXT(64, "the commit you reviewed")},
                                                  ["issue", "tip"]),
               user_only=True,
               doc="Merge an issue: fast-forward its base branch to the commit you reviewed, then close it. Yours alone.")
    reg.define("issue.set", issue_set, _obj({"issue": ISSUE, "rebase": {
                   "type": "boolean", "description": "rebase its branch onto its base's latest commit (aborted, "
                                                     "changing nothing, on a conflict)"}}, ["issue"]),
               user_only=True, doc="Bring an issue up to date with its base (rebase: true). Yours alone.")
    reg.define("issue.remove", issue_remove, _obj({"issue": ISSUE}, ["issue"]), user_only=True, destructive=True,
               doc="Discard an issue: its session, worktree and branch, commits and uncommitted changes included. "
                   "Yours alone.")
    reg.define("grovy.report.new", grovy_report_new, _obj({
                   "note": TEXT(4000, "what's wrong"), "context": TEXT(200_000, "what was on the screen"),
                   "ask": {"type": "boolean", "default": False}}, ["note"]),
               user_only=True, doc="File an issue in grovy's own repository (the Report overlay). Yours alone.")
    reg.define("grovy.restart", grovy_restart, user_only=True, destructive=True,
               doc="Restart grovyd from the code on disk (checked to load first). Sessions keep running. Yours alone.")
    reg.define("grovy.update.get", grovy_update_get, _obj({"check": {
                   "type": "boolean", "default": False, "description": "ask GitHub now (yours alone), not the daily "
                                                                       "check's answer"}}),
               doc="Whether grovy is up to date, from the daily check (or, with check, asking now).")
    reg.define("login.get", login_get, user_only=True,
               doc="The login token, for a link to sign in on another device. Yours alone.")
