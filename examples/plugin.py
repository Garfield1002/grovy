"""Example grovy plugin: copy to ~/.config/grovy/plugins/worktime.py and restart grovy
(`systemctl --user restart grovy`). It counts how long each session has spent working since grovy started, and
serves the totals at /api/x/worktime/totals.

A plugin runs inside the daemon. It defines setup(grovy) and uses only `grovy` (grovy's own plugins, in plugins/ in the
grovy folder, are written the same way: read plugins/git.py for a longer example):

    grovy.on("event", fn)    fn(session, record): each event the conversation records (a copy). record["type"] is a hook
                             name (UserPromptSubmit, Stop, ...) or grovy's own (Interrupted, Page, ...). A web (SDK)
                             session adds CommandResult (data: prompt, text, error: the output of a built-in command
                             such as /context, which gives no Stop) and Settings (data: model, effort or mode: changed
                             from the phone). A reply to read aloud, log or forward is still only "Stop".
    grovy.on("state", fn)    fn(session, old, new): a session's state changed (idle, working, needs_input, ...). On a hub
                             it also gets other machines' sessions (named "pc:NAME"), as their lists are refreshed
    grovy.on("notify", fn)   fn(session, kind, text): the moments GROVY_NOTIFY_CMD runs (kind: input, done, error)
    grovy.route(method, path, fn)   GET or POST /api/x/PLUGIN/PATH, behind grovy's login; fn(request) returns
                             something JSON-able, or (status, value). request.query (GET), request.body (POST).
                             Call it with grovy.api() from custom.js (a GET needs its X-Grovy header, so a link
                             can't trigger it); keep GET routes read-only all the same. 30s deadline.
                             A route runs on the machine it is addressed to (a session "pc:NAME", or grovy.api's
                             {machine}): your plugin's state (files, settings, caches) is per machine, and a machine
                             without your plugin answers 404 with code "no-plugin". The machine is named by an
                             X-Grovy-Machine header (grovy.api sends it): a `peer` query or body field is yours.
    grovy.command(fn)        fn(cmd) answers `grovy x PLUGIN ...` run inside a session (one handler per plugin): give
                             the session's Claude a verb. cmd.args (the words after the plugin name), cmd.session,
                             cmd.cwd (for a relative path). Return the text to print, or (status, text). 30s deadline.
    grovy.download(path, name=None, session=None)   offer a file on disk to the phone; returns a "/xfile/.." URL to put
                             in a widget or a page. The file is NOT copied: grovy serves it from `path` (absolute),
                             behind its login, always as a download. (grovy's built-in share plugin uses both of these.)
    grovy.sessions(), grovy.session(name)   the session list / one session's detail (copies)
    grovy.send(session, text)               send a message, with the phone's rules (never forced)
    grovy.conversation(session)             {id, path, cwd} of a local session's Claude transcript (read only; cwd: the
                                            folder it was started in), or None (nothing said yet, ended, other computer)
    grovy.start_session(name, folder, resume=None, like=None, kind=None)   start a session like ＋ → New session;
                                            resume: a saved conversation id of that folder; like: a session whose model,
                                            "ask before tools" and backend it keeps; kind: "sdk" (headless Claude, the
                                            default) or "tui" (its terminal UI), instead of like's; (status, message)
    grovy.resume(session)                   restart an ended session's conversation (⋯ → Resume); (status, message)
    grovy.stop_if_quiet(session, seconds)   stop a session only if it is idle/error, has no background work, no pending
                                            request or prompt, and was quiet for `seconds`; (status, message)
    grovy.extension_on(name)                whether a page extension is switched on in ⚙ → Extensions
    grovy.setting(key)                      one of this machine's settings (⚙ → Machines, e.g. "idle.minutes")
    grovy.set_setting(key, value)           change it, validated as from ⚙ → Machines -> (status, body)
    grovy.trusted_projects()                 the folders a session may start in (main checkouts and worktrees), a list
                                             (any_account=True: also those only another Claude account trusts)
    grovy.config_dir()                       the folder of your own grovy files (~/.config/grovy)
    grovy.projects()                         the projects an issue can start in: [{path, base, recent}] (runs git)
    grovy.start_issue(folder, text, start=None, name=None, note=None, kind="sdk")   start an issue of your own, like ＋ → New
                             issue: a session in a new worktree of `folder`, first message `text`; start: the commit to
                             branch from; note: what Claude is told at SessionStart. No Finish issue for it: you end it
                             with grovy.close_issue(name, idle_only=True) (refused while Claude works, by default).
                             grovy.issues() lists yours. (The github plugin's review sessions are made this way.)
    grovy.publish()                          every open page fetches the session list again (not on a headless graft)
    grovy.log(text)                          a line in grovy's log (journalctl --user -u grovy)
    grovy.data_dir()                        a folder of the plugin's own for its files (private, kept across restarts)

The on() callbacks run one at a time on a thread of their own; each route call on a thread of its own. on() and route()
only work inside setup(). If setup() fails or takes over 10s, the plugin is skipped; if a callback fails, the error is
logged and grovy carries on. GROVY_PLUGINS=0 turns plugins off.

To show the totals on the phone, add to ~/.config/grovy/custom.js:

    grovy.menu("Working time", async () => {
      const t = await grovy.api("/api/x/worktime/totals");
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

    @grovy.route("GET", "totals")
    def totals(request):
        with lock:
            now = time.time()
            return {s: round(total.get(s, 0) + (now - since[s] if s in since else 0)) for s in set(total) | set(since)}
