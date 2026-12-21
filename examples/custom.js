/* grovy custom script: copy to ~/.config/grovy/custom.js (grovy setup does this) and edit.
   It runs in the grovy page after grovy's own script and its built-in extensions (extensions/ in the grovy folder,
   such as the context bar: read them for longer examples). It is picked up on the next page reload (no daemon
   restart), and it's kept outside the repo, so `git pull` never conflicts with it. Everything below is commented out.

   Use only the `grovy` object; the rest of the page's code may change between versions.

     grovy.h(tag, attrs, ...children)   build DOM safely (text is never parsed as HTML)
     grovy.md(text)                     markdown -> DOM, the way replies are drawn
     grovy.api(path, body?, {machine}?) call grovy's API (GET, or POST with a JSON body), plugins' routes included.
                                        {machine: "pc"} runs it on that machine (plugin routes: an X-Grovy-Machine header; others peer= /
                                        body.peer; a plugin's own `peer` param is untouched), for a route with no session; a "pc:NAME" session already goes to its machine. A failed call's
                                        Error has .code when the daemon sent one (e.g. "no-plugin")
     grovy.machines()                   [{name, state, local, version, api, plugins, features, skew}]: the machines this page can
                                        address. The hub itself is {name: null, local: true} (pass no machine for it),
                                        absent on a gateway. version/api/plugins are null until read; api 0 is an older
                                        grovy; skew: it runs another release than this trunk; features: short names of
                                        what its grovy supports beyond the API number ("sdk-settings"), empty if unread
     grovy.isNoPlugin(err, machine?)    does this error from grovy.api mean the plugin isn't on that machine? true for code "no-plugin",
                                        and for "not found" from a graft too old to send that code (api 0)
     grovy.machineHas(machine, plugin)  true/false: does that graft have the plugin? null when unknown (always for this machine): try the route
     grovy.machineSettings(fn)          add a section to ⚙ → Machines → NAME: fn(machine, info) returns a node or null
     grovy.openMachine(name?)           open ⚙ → Machines → NAME (null: this computer; no argument: the only machine's sheet, or the list)
     grovy.canOpenMachine() (whether a Machines sheet can open), grovy.onOpenMachine(fn)            what openMachine runs (the Machines extension sets it; a later call replaces it)
     grovy.machineOf(session)           "pc:NAME" -> "pc"; a session of this machine -> null
     grovy.defaultMachine()             where a one-machine flow starts: null (this computer), on a gateway the first online graft
     grovy.machineBar(cur, pick)        a "Machine" chooser for a sheet (pick(name), null: this computer), or null with one machine
     grovy.ask(msg, ok) / grovy.say(msg)    a yes/no dialog (-> Promise<boolean>) / a message
     grovy.sheet(...nodes), grovy.closeSheet()   open your own dialog (a leading {pane:true} makes a tall reading
                                        pane for long content — on a wide screen a side panel on the right that the
                                        conversation sits beside, rather than a modal; near-full-height on a phone)
     grovy.paneFull(on)                 take the open reading pane full screen (on: true/false; none: toggle; null: just
                                        read) -> whether it is full now; {pane:true, full:true} opens one that way. Esc leaves
                                        it; add pinned:true for a page built around the pane: no ✕, and Esc leaves it be
                                        (keep it for a wide screen: a full pane on a phone has nothing to close it)
     grovy.highlighter(fn)              supply syntax colours (the git extension does): fn(path, text) -> one array of
                                        nodes (strings and elements) per line of text, or null for a file it can't colour
     grovy.highlight(path, text)        what the highlighter says (null: plain text)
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
                                        Error with a readable message for bad input. Tell Claude about it in
                                        ~/.config/grovy/instructions.md (added to every session's instructions).
     grovy.permission(tool, render)     your own card for a tool's permission request: render(p, {decide, choose, deciding})
                                        returns nodes; p is {tool_name, tool_input, status}; decide("allow"|"deny",
                                        message?) sends the decision (a deny message goes to Claude); choose("auto"|"manual") answers
                                        Claude Code's plan dialog in the terminal (plan requests only: it presses that option of Claude Code's dialog). Too-large
                                        requests keep the generic card. plan-mode.js uses it for ExitPlanMode.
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
                                        items() returns [{label, run, sub, danger, disabled}];
                                        a third argument {append: true} keeps the node's own items (Copy, Quote)
     grovy.tip(node, label, {combo})    a button's hover tooltip and accessible name; with a combo (written as for
                                        grovy.key) the tooltip shows it too, "Send (Ctrl+Enter)", on a keyboard.
                                        Returns the node, so wrap a button you build. grovy's own buttons get one free.
     grovy.key(combo, run, {label})     a shortcut such as "Ctrl+J", "Alt+Shift+N", "Ctrl+?" or "F2" (Cmd counts as
                                        Ctrl). It needs Ctrl or Alt (F-keys excepted) and can't be one of grovy's own
                                        (Ctrl+Enter sends, Alt+↑/↓ switch session). Binding Ctrl+K overrides the
                                        command palette it otherwise opens. label names it in Settings → Keyboard
                                        shortcuts (optional).
     grovy.on("render", (node, event))  a message was drawn: add to it
     grovy.on("update", (state, detail)) the open session changed (a copy of its state); detail.lastEventId
                                        is its newest event's id, detail.events its
                                        recent hook events (a reply is a "Stop" event: data.last_assistant_message; a
                                        built-in command's output in a web session is "CommandResult": data.text)
                                        and detail.permissions the requests waiting on you
     grovy.on("route", session)         another session (or the home screen) was opened
     grovy.on("beforeroute", session)   just before it: grovy.session is still the session being left and its sheet still open
     grovy.on("send", text)             return new text to send instead, or false to keep it from being sent
                                        (answer at once: an async hook stops the send)
     grovy.on("quote", (block, {text, who, from})) a selection is being quoted: block is the "> Claude:\n> …" text, from the
                                        message or card it was selected in; return true to put it somewhere of your own
                                        (the message box is then left alone). plan-mode.js: the plan's reject box.
     grovy.on("remove", sessions)       sessions were removed from the list (copies of their last state): offer to clean up
     grovy.extension(name, setup, {about})   a named extension: setup(grovy) runs at start-up; about is its
                                        line in ⚙ → Extensions, where it can be switched off
     grovy.disable(name)                turn off a built-in extension, e.g. grovy.disable("context-bar") (or switch
                                        it off in ⚙ → Extensions, which needs no code)
     grovy.extensions                   the named extensions, whether each is on, and their about lines
     grovy.trunkOnly                    true on a gateway (no sessions of its own): don't offer what needs them
     grovy.newSessionStep(fn)           ＋ → New session, after a folder is picked: fn(folder, {machine, done, back})
                                        returns the nodes of a step to show instead (or nothing to carry on); done(path)
                                        carries on with that folder, back() returns to New session. May be async.
                                        (The Worktrees extension asks which worktree to start in.)
     grovy.sessionMark(fn)              the session list: fn(session) returns {text, title?, class?} for a small mark
                                        beside the name (class: a styling hook of yours), or nothing. grovy.redraw()
                                        draws the list again; grovy.on("sessions", list) says it was drawn.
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


/* A widget type of your own. In ~/.config/grovy/instructions.md, tell Claude:
     For short task lists, use a ```widget block: {"type":"todo","items":["first task","second task"]}

grovy.widget("todo", spec => {
  if (!Array.isArray(spec.items) || !spec.items.length) throw new Error("items must be a non-empty list");
  return grovy.h("ul", {}, ...spec.items.slice(0, 50).map(t => grovy.h("li", {}, String(t))));
});
*/
