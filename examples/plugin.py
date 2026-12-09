"""Example grovy plugin: copy to ~/.config/grovy/plugins/worktime.py and restart grovy
(`systemctl --user restart grovy`). It counts how long each session has spent working since grovy started, and
serves the totals at /api/x/worktime/totals.

A plugin runs inside the daemon. It defines setup(grovy) and uses only `grovy` (grovy's own plugins, in plugins/ in the
grovy folder, are written the same way: read plugins/git.py for a longer example):

    grovy.on("event", fn)    fn(session, record): each event the conversation records (a copy)
    grovy.on("state", fn)    fn(session, old, new): a session's state changed (idle, working, needs_input, ...)
    grovy.on("notify", fn)   fn(session, kind, text): the moments GROVY_NOTIFY_CMD runs (kind: input, done, error)
    grovy.on("stop", fn)     fn(): grovyd is stopping on purpose (SIGTERM, Ctrl-C); the Api is closed by then: let go
                             of what you hold outside grovy (processes you started). 3s for all plugins. Never on a
                             crash or kill: check at the next start too
    grovy.route(method, path, fn)   GET or POST /api/x/PLUGIN/PATH, behind grovy's login; fn(request) returns
                             something JSON-able, or (status, value). request.query (GET), request.body (POST).
                             Call it with grovy.api() from custom.js (a GET needs its X-Grovy header, so a link
                             can't trigger it); keep GET routes read-only all the same. 30s deadline.
    grovy.command(fn)        fn(cmd) answers `grovy x PLUGIN ...` run inside a session (one handler per plugin): give
                             the session's Claude a verb. cmd.args (the words after the plugin name), cmd.session,
                             cmd.cwd (for a relative path). Return the text to print, or (status, text). 30s deadline.
                             A verb that does what one of your commands does calls cmd.check("NAME", args) first
                             (raises grovy.Error unless the caller's grants allow that command): never a way around them.
    grovy.download(path, name=None, session=None)   offer a file on disk to the phone; returns a "/xfile/.." URL to put
                             in a widget or a page. The file is NOT copied: grovy serves it from `path` (absolute),
                             behind its login, always as a download. (grovy's built-in share plugin uses both of these.)
    grovy.protected(path)    None, or why `path` is in grovy's own folders (settings, state: grants.json, peers.json,
                             the login token). A plugin reading or writing a file itself (not via a grovy:path argument
                             the grants see) refuses such a path to every caller but the user (call.caller.is_user).

  Commands (docs/commands.md): named, typed actions every surface calls the same way: the CLI (`grovy worktime
  total get`), the page (grovy.call in custom.js), scripts (grovy.call in Python), Claude, other plugins.
    grovy.define(name, fn, args=None, doc=..., read=False, depends=None, user_only=False, destructive=False, ...)
                             (or @grovy.define(name, args=...)): the command PLUGIN.NAME ("total.get" here becomes
                             worktime.total.get). Name it noun first, verb last, with one of grovy's verbs (list get new
                             remove set rename start stop restart resume send answer cancel finish open; another loads
                             with a warning, shown by `grovy plugin list`). args: a JSON Schema of its one object of
                             named arguments ({"type": "object", "properties": ..., "required": [...]}), or just the
                             properties (each without a "default" is required); {"$ref": "grovy:session"} takes a
                             session's name (or self), {"$ref": "grovy:path"} a path (made absolute and canonical),
                             {"$ref": "grovy:entry"} a path whose folder is canonical and last part kept (a link
                             itself, for what renames or removes).
                             fn(call): call.args (checked, defaults filled), call.caller (call.caller.is_user: the
                             phone), call.session (the calling session, or None), call.cwd, call.deadline. Return a
                             JSON value, or raise grovy.Error(code, message, data=None) with code invalid, not_found,
                             denied, conflict, unavailable or failed; a route's (status, value) answer works too (and
                             call.query/call.body are call.args, so a route's function can serve as a command's).
                             read=True for one that changes nothing; depends: the invalidation keys a watch over it is
                             recomputed on ("worktime", "worktime:{session}"); user_only=True for what is the user's
                             own decision (only the phone may run it: grovy's github plugin posts and merges this way);
                             user_only_args=["name"]: arguments only the phone may give (anyone else giving one, even
                             its default value, is denied: grovy's http plugin's bind);
                             destructive=True asks "are you sure?" on the phone; every=SECONDS: a watch over a costly
                             read is recomputed at most that often. Runs like a route: a thread of its own, 30s, never
                             under grovy's lock (2 of the 8 slots are kept for the phone; any other caller gets 3 at
                             most). Who else may call it is up to the user's grants; call.caller says who it is (from
                             your own terminal you are "local", not the user: user_only commands are the phone's).
                             other_session="ask" or "ask_sessions": by default, acting on another session's things
                             asks the user first (as typing into one, or as stopping one: then only a session acting
                             on another's asks), except on a session the caller started (needs an in_session type).
                             full_power=True: it gives its caller your full power (as running a program does):
                             refused to another machine's callers and to a session with grants of its own that don't
                             name it; a rule a session made asks. rest=True: on the command line its last positional
                             (a list of text) takes the rest of the line as it is, options included.
                             search=: it is a search provider, so `grovy search` / search.find (and the page's
                             Search) look in it too, as the caller, under the caller's grants (only a command that
                             changes nothing can be one). search=True: it takes {query, limit} and returns {"hits":
                             [...], "more": bool}, each hit {title, snippet, kind, score 0..1, data, actions: [{cmd,
                             args, label}]} (actions[0] opens it: a hit whose actions[0] the caller may not run isn't
                             shown). Or adapt a list command: search={"kinds": ["note"], "args": lambda q: {},
                             "hits": lambda result, q: [...], "budget": 3}: q.text, q.words, q.want (how many),
                             q.match(title, *more) (0 if a word is missing), q.snippet(text). Unloading the plugin
                             removes it. See the worktime example below and docs/DESIGN.md ("Search").
    grovy.type(name, schema, resolve, complete)   a domain type PLUGIN:NAME for {"$ref": "PLUGIN:NAME"} arguments:
                             resolve(value, call) gives the canonical value or raises grovy.Error("not_found", ...);
                             complete(prefix, call) lists candidates for pickers and tab completion. in_session=True:
                             canonical values are SESSION/...; a call naming one names that session too (its grants,
                             other_session). listed_by="process.list": a caller other than you gets candidates only
                             where its grants allow that command of yours. plugins/taskmgr.py uses all three.
    grovy.call(name, args, caller=None)   run any command: as this plugin (never the user: grants decide, user_only
                             ones are refused), or on behalf of `caller`, a call.caller you were given. Raises grovy.Error.
                             Passing on the phone's call.caller (call.caller.is_user) acts as the user: everything
                             only they may do included (prompt.send force, permission.answer, ...). Do that only for
                             what the user just asked your command to do, never later or for another caller.
    grovy.invalidate(key, ...)   what `key` names changed: watches over read commands depending on it are recomputed
                             (watchers hear only if the result really changed).
    grovy.watched(key)       whether someone watches a read command depending on `key` now (poll only then)
    grovy.authorize(call, [(type, value)])   the grants' answer for this call's caller on more resources: (allow|ask|deny, why)
    grovy.protected(path, tree=False)   why anyone but the user may not act on `path` (grovy's own folders: settings,
                             state, the login token...; tree: a folder holding them counts), or None
    grovy.own_folders()      {(device, inode)} of grovy's own folders: compare folders a walk enters with them

    grovy.fn(input=SCHEMA, doc="")   the schema of a twig function argument (where, sort_by): the caller gives
                             source or a core, checked against `input` before your command runs.
    grovy.where(call, items, label=None)   items through the call's own `where` / `sort_by` arguments, as grovy's
                             list commands do: run on the caller's twig budget, never a guess (a condition that isn't
                             true or false is invalid for the whole call). plugins/files.py uses both.
    grovy.mine(caller, session)   whether that session is the caller's own (the user; the session itself; one it
                             started): what to show only them (taskmgr shows command lines this way).
    grovy.panes(fresh=False)   {pid of each session pane's process: session name}, where each session's process
                             tree starts (raises RuntimeError when tmux can't answer).
    grovy.cell(value, caller=None)   a value others can watch (`grovy watch`): .handle to hand out, .set(value), .remove().
    grovy.stream(name=None, type=None, path=None, caller=None)   bytes others can read: open (.write, .close) or, with
                             path, a file as it is now (its original bytes or nothing; never copied). .handle, .url.
    grovy.promise(caller=None)   one value, later: .handle to hand out ({"$promise": id}), .resolve(value) or
                             .reject(code, message), once. Holders read it with `grovy promise get ID --wait S`. Pending
                             when grovyd restarts: rejected ("interrupted"), never resolved later.
                             caller= (all three): a call you were given (or its .caller): the object is that caller's
                             (revoked when their grant for that call is), not your plugin's.
    grovy.principal(caller)  a stable id for who a caller is ("user", "local", "session:<stable id>", ...; a rule's is
                             its creator's), to remember who owns what across restarts and renames; None: can't tell.
    grovy.authorized(call)   whether the authority a call you were given had still holds (its caller may still run
                             that command on those resources): re-check it in work that outlives the call.
    grovy.jobs(noun, run)    work that outlives its call, as grovy's transfer plugin does it (grovylib/jobs.py): a
                             record kept in data_dir(), a watchable state, a log stream, a result promise, a cancel
                             Callable; owner-only; `interrupted` (never re-run) if grovyd restarts. run(ctx) gets
                             ctx.args, ctx.progress(**f), ctx.log(record), ctx.check() (cancel), ctx.partial_name(n),
                             ctx.partial(path) (just created: removed if grovyd restarts first), ctx.settled(path),
                             ctx.progress_now(**f) (saved at once), ctx.private (jobs.new(..., private=): memory
                             only). Option on_interrupted(record): once per job grovyd stopped under (exec.py).
                             jobs.new(call, args, progress, context=obj): ctx.context is obj (in memory only: the
                             call, say, to re-check its authority as it goes). Several kinds per plugin: one
                             grovy.jobs per noun (the first ever made keeps data_dir()/jobs.json, remembered in
                             data_dir()/jobs.kind; others data_dir()/jobs-NOUN/). Options running_owner=N (at most N
                             of one owner's running at once), user_free=True (yours never queued).
    grovy.contained(caller)  None, or why the caller may run inside a container of its own (a launcher's session,
                             one grovy can't tell about, another machine's session): refuse what would escape it
    grovy.environ(caller)    the environment for a program started for a caller (a session's: its GROVY_SESSION and
                             GROVY_SOCK, so the program is that session to grovy)
    (Defined commands and types live while the plugin is loaded: a plugin that fails to load leaves none behind.)
    grovy.sessions(), grovy.session(name)   the session list / one session's detail (copies)
    grovy.send(session, text)               send a message, with the phone's rules (never forced)
    grovy.trusted_projects()                 the folders a session may start in (main checkouts and worktrees), a list
    grovy.config_dir()                       the folder of your own grovy files (~/.config/grovy)
    grovy.projects()                         the projects an issue can start in: [{path, base, recent}] (runs git)
    grovy.start_issue(folder, text, start=None, name=None, note=None)   start an issue of your own, like ＋ → New
                             issue: a session in a new worktree of `folder`, first message `text`; start: the commit to
                             branch from; note: what Claude is told at SessionStart. No Finish issue for it: you end it
                             with grovy.close_issue(name, idle_only=True) (refused while Claude works, by default).
                             grovy.issues() lists yours. (The github plugin's review sessions are made this way.)
    grovy.log(text)                          a line in grovy's log (journalctl --user -u grovy)
    grovy.data_dir()                        a folder of the plugin's own for its files (private, kept across restarts)

The on() callbacks run one at a time on a thread of their own; each route call on a thread of its own. on(), route(),
define() and type() only work inside setup(). If setup() fails or takes over 10s, the plugin is skipped; if a callback fails, the error is
logged and grovy carries on. GROVY_PLUGINS=0 turns plugins off.

It also defines the command worktime.total.get (`grovy worktime total get`, or `grovy worktime total get t1`). To show
the totals on the phone, add to ~/.config/grovy/custom.js:

    grovy.menu("Working time", async () => {
      const t = await grovy.call("worktime.total.get");
      grovy.say(Object.entries(t).map(([s, sec]) => `${s}: ${Math.round(sec / 60)} min`).join("\\n") || "Nothing yet.");
    }, {where: "both"});
"""
import threading
import time

lock = threading.Lock()   # callbacks and routes run on different threads
since, total = {}, {}


def setup(grovy):
    @grovy.on("state")
    def changed(session, old, new):
        with lock:
            if old == "working" and session in since:
                total[session] = total.get(session, 0) + time.time() - since.pop(session)
            if new == "working":
                since[session] = time.time()
        grovy.invalidate("worktime")   # a watch over worktime.total.get is recomputed

    def totals():
        with lock:
            now = time.time()
            return {s: round(total.get(s, 0) + (now - since[s] if s in since else 0)) for s in set(total) | set(since)}

    grovy.route("GET", "totals", lambda request: totals())   # the older way: /api/x/worktime/totals

    @grovy.define("total.get", args={"type": "object", "properties": {
                      "session": {"$ref": "grovy:session", "description": "only this session"}}},
                  read=True, depends=["worktime"], doc="Seconds each session has spent working since grovy started.",
                  # in `grovy search NAME` too: a hit per session whose name matches, opening this command for it
                  search={"kinds": ["worktime"], "args": lambda q: {}, "hits": lambda result, q: [
                      {"title": f"{s}: {sec // 60} min working", "score": q.match(s), "data": {"session": s},
                       "actions": [{"cmd": "worktime.total.get", "args": {"session": s}}]}
                      for s, sec in result.items() if q.match(s)]})
    def total_get(call):
        t, s = totals(), call.args.get("session")
        return t if s is None else {s: t.get(s, 0)}
