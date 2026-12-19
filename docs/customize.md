# Make grovy yours

[← README](../README.md)

Everything here lives in `~/.config/grovy/`, outside the grovy folder, so updates never overwrite it.

- **Extensions:** ⚙ → Extensions on the home screen switches built-in parts on or off (math, widgets, git,
  issues, help, Claude in Chrome...) for all your devices; reload to apply.
- **Unread:** on by default (⚙ → Extensions). A blue dot marks a session when Claude finishes, asks you something, fails or
  ends while you weren't looking (in the list of sessions only). Opening the session reads it, on all your
  devices at once; a page that is hidden doesn't count. With other machines connected, theirs are marked too.
- **Idle:** off until you switch it on in ⚙ → Extensions. It then stops sessions that have been idle for 30 minutes
  (change it in the home menu → Idle timeout). A session that is working, running a background command or subagent,
  or waiting for your answer is never stopped, and a stopped one can be resumed. After you switch it on, nothing is
  stopped until it has been on for the whole timeout. grovy can't see work Claude scheduled for later (a loop, a
  cron job) or a terminal you are reading, so those don't count as activity.
  With a gateway or other machines connected, Idle's entry opens ⚙ → Machines → the machine: its switch and timeout are
  set there for each machine, from wherever you are (a machine's own page isn't needed). A machine on an older grovy is
  updated first (`grovy update` on it).
- **Where new worktrees go:** `~/.config/grovy/worktrees.json`, for example
  `{"path": "~/Documents/worktrees/{repo}/{name}"}`. `{repo}` is the project's folder name, `{repo_path}` its full
  path, `{name}` what you called the worktree. Add `"repos": {"/path/to/project": "/elsewhere/{name}"}` to differ for
  one project. Without the file they go in `<project>/.claude/worktrees/NAME`. Worktrees you made yourself, anywhere,
  are found anyway.
- **Themes:** ⚙ → Theme on the home screen picks a look for all your devices (grovy comes with *nature*: ink on
  paper, serif titles). To make your own, copy [`themes/nature.css`](../themes/nature.css) to
  `~/.config/grovy/themes/NAME.css` and change it; it shows up in the list.
- **Looks:** edit `~/.config/grovy/custom.css`. It starts with the colour names you can change (your message
  bubbles, accents, backgrounds, in light and dark mode). Reload the page to see it.
- **Your own buttons, shortcuts and widgets:** `~/.config/grovy/custom.js` can add items to the menus (⋯, ⚙, ＋) or the
  right-click menu, keyboard shortcuts, buttons under Claude's replies, or new kinds of widgets, and switch off or
  replace built-in parts such as the context bar. It starts with examples to uncomment (if you installed grovy
  before it existed, copy [`examples/custom.js`](../examples/custom.js) there). Reload the page to see it.
- **Telling Claude something in every session** (for example how to use your new widget): write it in
  `~/.config/grovy/instructions.md`.
- **Behind the scenes:** a Python file in `~/.config/grovy/plugins/` can react to what your sessions do (log it,
  send it somewhere, answer in your place) and give your `custom.js` its own data. See
  [`examples/plugin.py`](../examples/plugin.py) (it can start sessions as SDK or Terminal with `kind`, and see a command's
  output, a `CommandResult` event, and settings changes). With several machines connected, a plugin runs on the machine its
  sessions are on, and what it keeps (settings, files) is per machine: install it on each.
- **Anything else:** grovy is plain Python and one HTML file, with no dependencies and nothing to build. The easiest
  way to change it is to ask Claude, in a grovy session opened on the grovy folder: it knows how to change grovy
  safely while you use it.

Each grovy session gets about 450 tokens of instructions about widgets and pages. `GROVY_WIDGETS=0` in grovy's
environment turns that off.
