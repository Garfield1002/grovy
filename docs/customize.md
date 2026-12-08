# Make grovy yours

[← README](../README.md)

Everything here lives in `~/.config/grovy/`, outside the grovy folder, so updates never overwrite it.

- **Extensions:** ⚙ → Extensions on the home screen switches built-in parts on or off (math, widgets, git,
  issues, help...) for all your devices; reload to apply.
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
  right-click menu, keyboard shortcuts, commands of your own for the command palette, buttons under Claude's
  replies, or new kinds of widgets, and switch off or replace built-in parts such as the context bar. It starts with examples to uncomment (if you installed grovy
  before it existed, copy [`examples/custom.js`](../examples/custom.js) there). Reload the page to see it.
- **A new kind of widget:** draw it in `custom.js` (`grovy.widget`), and describe it in
  `~/.config/grovy/widgets/NAME.json`: its name, a one-line description, the fields it takes (a JSON Schema) and an
  example (see [`examples/widget.json`](../examples/widget.json)). Claude then finds it in `grovy help widget`, every
  session hears its name, and the phone checks what Claude writes against it. (Replacing a built-in widget in
  `custom.js` works the same way: without a file of yours for it, your code gets the block as Claude wrote it.) A file with a mistake is skipped and
  `grovy widget list` says why.
- **Telling Claude something in every session**: write it in `~/.config/grovy/instructions.md`.
- **Behind the scenes:** a Python file in `~/.config/grovy/plugins/` can react to what your sessions do (log it,
  send it somewhere, answer in your place), give your `custom.js` its own data, and add commands of its own that you,
  your scripts and Claude can run (`grovy NAME ...`; `grovy plugin list` shows what each plugin adds). See
  [`examples/plugin.py`](../examples/plugin.py).
- **Anything else:** grovy is plain Python and one HTML file, with no dependencies and nothing to build. The easiest
  way to change it is to ask Claude, in a grovy session opened on the grovy folder: it knows how to change grovy
  safely while you use it.

Each grovy session gets a two-line hint (about 85 tokens) saying the phone draws widgets and that `grovy help`
explains the rest; Claude reads more only when it needs it. `GROVY_WIDGETS=0` in grovy's environment turns the hint
off.
