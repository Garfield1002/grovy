/* grovy custom script: copy to ~/.config/grovy/custom.js (grovy setup does this) and edit.
   It runs in the grovy page after grovy's own script and its built-in extensions (extensions/ in the grovy folder,
   such as the context bar: read them for longer examples). It is picked up on the next page reload (no daemon
   restart), and it's kept outside the repo, so `git pull` never conflicts with it. Everything below is commented out.

   Use only the `grovy` object; the rest of the page's code may change between versions.

     grovy.h(tag, attrs, ...children)   build DOM safely (text is never parsed as HTML)
     grovy.md(text)                     markdown -> DOM, the way replies are drawn
     grovy.api(path, body?)             call grovy's API (GET, or POST with a JSON body), plugins' routes included
     grovy.call(name, args?, {machine}?)   run one of grovy's commands ("session.list", "page.remove" ...; `grovy help`
                                        lists them, with their arguments) as you: -> Promise of its result; a
                                        failure rejects with an Error whose .code is invalid, not_found, denied,
                                        conflict, unavailable or failed. A session or page named "pc:..." runs on
                                        that machine; {machine: "pc"} runs any command there
     grovy.define(name, run, {doc, label, args})   a command of the page's own: in the command palette (Ctrl/⌘+K)
                                        by name, and bindable to a key with grovy.key(combo, name); the CLI and
                                        agents don't see it. name is noun.verb ("notes.open"; not one of grovy's
                                        own nouns such as session or page); inside
                                        grovy.extension("notes", …) a name is made to start with "notes.". run(args)
                                        may be async; args, a schema like grovyd's ({type: "object", properties:
                                        {...}, required: [...]}), makes the palette ask for them with a form
                                        (run gets them checked against it, its defaults filled in)
     grovy.interactive(name, fn)        replace the form the palette builds for a command ("session.rename" ...):
                                        fn(args, {form}) gets the arguments already known (e.g. {session}), asks in
                                        its own way, then calls grovy.call; form() opens the usual form instead
                                        (it then does the confirming too: a destructive command isn't asked
                                        about unless fn asks)
     grovy.ask(msg, ok) / grovy.say(msg)    a yes/no dialog (-> Promise<boolean>) / a message
     grovy.sheet(...nodes), grovy.closeSheet()   open your own dialog (a leading {pane:true} makes a tall reading
                                        pane for long content — on a wide screen a side panel on the right that the
                                        conversation sits beside, rather than a modal; near-full-height on a phone)
     grovy.sheetOpen                    whether a sheet is open right now (yours or grovy's): don't replace one the
                                        user is reading or about to tap
     grovy.picker({items, title, …})    a searchable, sortable list for picking one item, to drop in a sheet;
                                        returns the node. title(x) is the main line, sub(x) the dimmed one (both
                                        strings); recent(x) a number (bigger = newer) adds a Recent ⇄ A–Z toggle
                                        (Recent default); onPick(x) is the tap handler; selected starts one picked;
                                        a 1-item list hides the search bar. (This is grovy's own folder/issue picker.)
     grovy.css(text)                    add styles of your own
     grovy.slot("composer")             an element above the message box (below the reply buttons) to add things to
     grovy.slot("header")               an element in the top bar, beside the session's status pill (hidden on the
                                        home screen): for a small button or two. Add elements, and hide one with
                                        its hidden attribute (el.hidden = true): the bar takes no room when all are hidden
     grovy.session, grovy.state         the open session's name (null on the home screen) / a copy of its state
     grovy.draft(text)                  put text in the message box for you to send
     grovy.send(text)                   send now, like the Send button (send hooks apply; false if one stopped it)
     grovy.promptBox(opts)              the message box as a component: markdown-as-you-type, a 📎 attach button
                                        (upload + file chips), a ✕ clear button, Ctrl/Cmd+Enter to submit. opts:
                                        placeholder, label, upload(file)->Promise<{path,name,size}>, onSubmit(text,
                                        atts), onInput(), onAttachments(). Returns {el, input, focus(), clearAll(),
                                        attachments(), outgoingText(), setAttachments(list), hasBusy()}; put .el in
                                        your UI (e.g. a sheet). The New issue form is built with it.

     grovy.widget(type, render)         a ```widget type Claude can draw: render(spec) returns nodes, and throws an
                                        Error with a readable message for bad input. Declare it in
                                        ~/.config/grovy/widgets/TYPE.json (examples/widget.json): Claude finds it in
                                        `grovy help widget`, and the page checks each block against its schema
                                        before render(spec) sees it.
     grovy.math(render)                 draw the LaTeX in replies yourself: render(tex, display) returns a node,
                                        or throws (the TeX then shows as written)
     grovy.menu(label, run, {where})    a menu item: where "session" (default, the open session's ⋯ menu), "home"
                                        (grovy's ⚙ Settings sheet), "new" (the ＋ button, for things to start) or
                                        "both"; add when: state => true/false to show it only sometimes (state: the
                                        open session's, null on the home screen); add section: "Conversation" |
                                        "Session" | your own name to group it under a header in the session menu.
                                        Every item also appears in the command palette (Ctrl/⌘+K). Add key: "Alt+J"
                                        for a shortcut (as for grovy.key), shown at the right of the item on a
                                        keyboard; it runs the item only where the menu would offer it
     grovy.contextMenu(node, items)     right-click items (a mouse only) for a node you drew, e.g. in render:
                                        items() returns [{label, run, sub, danger, disabled}]
     grovy.tip(node, label, {combo})    a button's hover tooltip and accessible name; with a combo (written as for
                                        grovy.key) the tooltip shows it too, "Send (Ctrl+Enter)", on a keyboard.
                                        Returns the node, so wrap a button you build. grovy's own buttons get one free.
     grovy.key(combo, run, {label})     a shortcut such as "Ctrl+J", "Alt+Shift+N", "Ctrl+?" or "F2" (Cmd counts as
                                        Ctrl). It needs Ctrl or Alt (F-keys excepted) and can't be one of grovy's own
                                        (Ctrl+Enter sends, Alt+↑/↓ switch session). Binding Ctrl+K overrides the
                                        command palette it otherwise opens. label names it in Settings → Keyboard
                                        shortcuts (optional). run may be a command's name instead ("session.list",
                                        or one made with grovy.define): it runs as from the palette
     grovy.on("render", (node, event))  a message was drawn: add to it
     grovy.on("update", (state, detail)) the open session changed (a copy of its state); detail.lastEventId
                                        is its newest event's id, detail.events its
                                        recent hook events (a reply is a "Stop" event: data.last_assistant_message)
                                        and detail.permissions the requests waiting on you
     grovy.on("route", session)         another session (or the home screen) was opened
     grovy.on("send", text)             return new text to send instead, or false to keep it from being sent
                                        (answer at once: an async hook stops the send)
     grovy.on("event", m)               every live-update message from grovyd, as it arrives: {session, ts} (session
                                        null for grovy-wide changes), plus `ask` (an id) when a call waits for your OK
     grovy.extension(name, setup, {about})   a named extension: setup(grovy) runs at start-up; about is its
                                        line in ⚙ → Extensions, where it can be switched off
     grovy.disable(name)                turn off a built-in extension, e.g. grovy.disable("context-bar") (or switch
                                        it off in ⚙ → Extensions, which needs no code)
     grovy.extensions                   the named extensions, whether each is on, and their about lines
     grovy.search(query, {kinds, limit, after})   search everything (grovyd's search.find, as you, plus every page
                                        searcher): {hits: [{kind, title, snippet, score, data, actions}], next,
                                        providers: [{source, state, error}], kinds}. ⋯ → Search everything uses it
     grovy.searcher(name, fn, {kinds})  add a page-side search provider: fn(query, {kinds}) returns (or resolves to)
                                        [{kind, title, snippet, score 0..1, data, run() or actions: [{cmd, args}]}]
                                        within 2 s; a hit's run() is what tapping it does. First page only
     grovy.runCallable({cmd, args, machine?})   run a hit's action as a tap does: a destructive command (or one grovy
                                        can't describe) asks you first, naming it. -> {ran: true, result} | {ran: false}
     grovy.newSessionStep(fn)           ＋ → New session, after a folder is picked: fn(folder, {machine, done, back})
                                        returns the nodes of a step to show instead (or nothing to carry on); done(path)
                                        carries on with that folder, back() returns to New session. May be async.
                                        (The Worktrees extension asks which worktree to start in.)
     grovy.sessionGroup(fn)             the session list: fn(session, sessions) returns {key, name?, tag?} to list
                                        sessions with the same key together (the first at top level, the others
                                        indented; name replaces the folder name on the card, tag follows it), or
                                        nothing to leave it. Sessions carry repo: {root, wt, name} (null outside git).

   Claude's words and tool inputs are untrusted: build with grovy.h / grovy.md, never innerHTML.
   An error in here shows up at the top of the page until you tap it; grovy itself keeps working. */


/* No context bar above the message box:

grovy.disable("context-bar");
*/


/* A ⋯ menu item that asks Claude to keep going:

grovy.menu("Continue", () => grovy.send("continue"), {sub: "Send “continue”"});
*/


/* Alt+R: put a standard request in the message box (you still review and send it):

grovy.key("Alt+R", () => grovy.draft("Review your last change for bugs before we go on."), {label: "Draft a review request"});
*/


/* A command of your own in the palette (Ctrl/⌘+K, type "todo"), and Alt+T for it:

grovy.define("todo.add", async ({text}) => grovy.draft("Add to the TODO list: " + text),
  {doc: "Draft a TODO for Claude", args: {type: "object", required: ["text"], properties: {text: {type: "string", maxLength: 200}}}});
grovy.key("Alt+T", "todo.add");
*/


/* The palette's session.resume as a list of the ended sessions, one tap each:

grovy.interactive("session.resume", async () => {
  const ended = (await grovy.call("session.list")).filter(s => s.state === "exited");
  grovy.sheet(grovy.h("h2", {}, "Resume"), grovy.picker({items: ended, title: s => s.name, sub: s => s.cwd,
    onPick: s => { grovy.closeSheet(); grovy.call("session.resume", {session: s.name}).catch(e => grovy.say(e.message)); }}));
});
*/


/* A "Read aloud" button under each of Claude's replies:

grovy.on("render", (node, e) => {
  if (e.type !== "Stop" || !e.data.last_assistant_message) return;
  const text = e.data.last_assistant_message;
  node.append(grovy.h("button", {class: "chip", onclick: () => speechSynthesis.speak(new SpeechSynthesisUtterance(text))},
    "Read aloud"));
});
*/


/* Never send a message that looks like it contains an API key:

grovy.on("send", text => /\bsk-[A-Za-z0-9_-]{20,}/.test(text) ? (grovy.say("That looks like a secret: not sent."), false) : text);
*/


/* A widget type of your own. Copy examples/widget.json to ~/.config/grovy/widgets/todo.json: Claude then finds the
   "todo" type in `grovy help widget`, and the page checks every block against its schema (a non-empty list of text,
   at most 50) before this sees it.

grovy.widget("todo", spec => grovy.h("ul", {}, ...spec.items.map(t => grovy.h("li", {}, t))));
*/
