"""grovy's code, one file per topic. Start here to find what to change.

Entry points (in the grovy folder):
  grovy.py       the `grovy` command, and the library scripts `import grovy` for (scriptlib.py)
  grovyd.py      the daemon: HTTP API + live updates for the browser, Unix socket for hooks and the CLI
  index.html     the whole web UI (one file; its map is at the top of its <script>)
  extensions/    built-in page features written against window.grovy, like a user's custom.js
  plugins/       built-in daemon plugins (git.py), written against the plugin Api, like a user's own

Shared:
  core.py        settings from the environment, paths, login token, JSON files, names, small text helpers
  client.py      talking to the daemon over its Unix socket

Claude sessions (used by the CLI and the daemon):
  claude.py      how a session's Claude starts: command line, --settings file (hooks, status line), instructions
  sessions.py    the registry (sessions.json); start, resume, rename, stop
  tmuxctl.py     tmux, and typing into Claude safely
  projects.py    Claude's own files: trusted folders, past conversations
  oom.py         keeping sessions out of the out-of-memory killer's way
  hook.py        the hook adapter Claude Code runs for every event (`grovy hook NAME`, `grovy statusline NAME`)

Commands (docs/commands.md: every action named, typed, documented, called the same way from everywhere):
  registry.py    the registry and dispatcher: define/call, domain types, error codes, who may call
  protect.py     grovy's own folders (settings, state, sockets): nobody but the user names them
  schema.py      the JSON Schema subset arguments are checked against
  corecmds.py    grovy's own commands (session.*, page.*, stream.*, ask.*, command.*, notification.*; rule.* are in
                 rules.py) and domain types
  machinecmds.py machine.list / machine.get: availability, cpu, load, memory, disks (Known, quantised), the sampler
  search.py      search.find (one query over every provider: a command defined with search=) and session.history.find
  hostinfo.py    the only host-specific reads (Linux /proc, statvfs) behind machine.get
  routecmds.py   phase 7's commands for what the older HTTP routes do (prompt.*, permission.*, session.new/restart/
                 cancel, model/theme/extension, project.*, issue.*, grovy.*, login.get)
  objects.py     watches (cells, and read commands recomputed on invalidation), streams, promises: handles, versions
  grants.py      grants: allow/ask/deny rules over command(resource), grants.json, never-grantable commands
  protect.py     grovy's own folders (settings, state, sockets): no caller but the user reads or writes them
  identity.py    who is on the shared socket: a session's pane process, a local caller, or you
  asks.py        calls a grant holds for the user's OK on the phone (Store feature, in memory only)
  twig.py        twig, the pure expression language: parser, core, printer, type checker, evaluator (its twin for
                 the page is extensions/twig.js; tests/twig_conformance.json keeps them in step)
  fns.py         twig at the boundary: function arguments (schema `fn`), compiled and checked; where/sort_by; fuel
  watches.py     watch specs that compose: map, filter, zip, every (the transports and rules follow them)
  records.py     a stream of JSON records by number (notifications: notification.list, stream rules)
  rules.py       rules: a watch or a stream + a twig returning commands, run as rule:ID on its creator's authority
  cmdclient.py   grovy.call for scripts and the CLI, over the socket
  cmdcli.py      `grovy NOUN VERB`, `grovy call`, `grovy help`: arguments from the schema, results formatted

Command line:
  cli.py         the `grovy` subcommands
  setupflow.py   `grovy setup`: the guided install (questions, one review, then apply)
  graft.py       setup's graft role: joining a trunk over ssh with a restricted key (and its cleanup)
  update.py      `grovy update`: fast-forward this folder, check it loads, restart the daemon
  remote.py      the CLI on another machine's sessions (MACHINE:NAME): a graft's API, or ssh to the trunk
  completion.py  bash tab completion: `grovy completion bash`, answered by `grovy __complete LINE`
  terminal.py    `grovy attach pc:NAME` and `grovy shell pc`: a terminal relayed by the graft's grovy over the tunnel
  install.py     doctor, url, tls init, and what setup and cleanup share (service unit, setup record, links)
  cleanup.py     `grovy cleanup`: undoes setup (from its record, setup.json)
  tls.py         optional HTTPS: which certificate the daemon serves; the one `grovy tls init` makes
  tui.py         the terminal UI setup and cleanup use: colours, step lines, arrow-key menus (stdlib only)
  qr.py          a tiny byte-mode QR encoder, for the scannable login code `grovy setup` ends with
  scriptlib.py   track/progress/note/log/show for scripts running inside a session

Daemon state (Store, in store.py, is assembled from one class per feature; all share self.lock):
  store.py       sessions, events, history, what the browser is sent
  states.py      session states and their timing rules
  tasks.py       background work a session left running
  perms.py       permission requests and questions: waiting for the user's decision, never guessing one
  prompts.py     the prompt queue: typing into idle sessions, steering busy ones, interrupting
  commands.py    the slash commands offered on the phone
  manage.py      start/resume/rename/restart/stop from the phone; reconciling with tmux
  pages.py       HTML pages Claude publishes, their sandbox, sharing
  live.py        live widgets scripts show and update
  steps.py       a turn's steps (Claude's text between tool calls, and the calls), read live from its transcript
  uploads.py     files sent from the phone
  issues.py      issues: a session in a git worktree of its own, merged back by fast-forward
  newproject.py  new projects: a blank repo or a clone in ~/dev, and Claude's trust question answered on your say
  notify.py      GROVY_NOTIFY_CMD
  plugins.py     daemon plugins: the built-in ones (plugins/) and the user's (~/.config/grovy/plugins/*.py)
  appearance.py  the theme and the page extensions the user turns on/off in ⚙, and the vetted reader for the page's
                 CSS/JS files: persistent per-device state with its own file I/O and locks, not Store.lock (grovyd's
                 load_index reads it; the HTTP API's set_theme/set_extension mutate it)

Other machines:
  peers.py       peers: another machine's grovyd shown here (pc:NAME) over an SSH reverse tunnel's Unix socket;
                 peers.json, proxying, the per-peer event stream (the hub side)
  peercmds.py    commands, watches and handles across machines: pc: arguments or machine forwarded to the peer
                 with the caller's principal attested (X-Grovy-Principal), results re-prefixed, handles proxied
  tunnel.py      the peer side: `grovy peer add/rm/ls/token/tunnel` and the SSH reverse tunnel that keeps it reachable
"""
