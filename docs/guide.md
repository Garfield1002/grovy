# Using grovy

[← README](../README.md)

Each Claude session runs in its own tmux session on your computer, exactly as if you had started `claude` in a
terminal. grovy listens to Claude's hooks and shows everything on a phone-friendly page. The terminal never goes
away: `grovy attach NAME` puts you in the real session (detach with Ctrl-b d).

## Sessions

- **The list:** every session with live status (working, idle, needs you), context used, and the last activity.
- **Start, resume, rename, stop:** ＋ starts something — a session in any trusted folder (or continue or fork a past
  conversation there), a quick issue, or a new project. The folder list has a search box and a Recent ⇄ A–Z sort, so
  it stays quick with many projects. ⚙ holds grovy's own settings, and **Help** — short in-app guides to grovy's
  features, starting with the issue loop. ⋯ on a session pins it to the top of the list
  (marked with a small pin, on every device), renames or stops it; an ended session can be resumed later.
- **Command palette:** ⚡ on the session list (⋯ → Search commands in a session), or `Ctrl`/`⌘`+`K` on a keyboard,
  opens one searchable list of everything you can do here plus a jump to any session or page — start typing and press Enter.
  Every grovy command is there too: type part of its name (or pick *All commands…*), fill in the short form, Run.
  *Restart grovy* there reloads grovy's daemon (after you change grovy itself); your sessions keep running.
- **Background work:** subagents and commands Claude left running show as "idle · 2 running"; tap the strip above
  the message box to see each one, how long it has run and what it is doing.
- **Model:** ⚙ → Model picks the Claude model new sessions start with (Opus 5.5, Sonnet 5.5, … or any name `claude
  --model` takes), or leaves it to your Claude Code settings. *New session* can pick another for one session. A
  running session switches on ⋯ → Update session.
- **Updating a session:** after `grovy update`, ⋯ → Update session gives a running session the newest grovy
  (Claude restarts and resumes the same conversation). Some features below need it on older sessions.
- **Up to date?** grovy checks GitHub once a day for a newer release and shows it under ⚙ ("Update available", or
  "Check for updates" to look now). To update, run `grovy update`. Turn the check off with `GROVY_UPDATE_CHECK=off`,
  or point it at your own fork with `GROVY_UPDATE_REPO=owner/repo`.

## Talking to Claude

- **Chat:** Claude's replies, rendered properly (tables, code, lists), plus what's happening now.
- **Messages:** type to Claude; messages wait in a queue while Claude is busy. `/` lists the skills and commands
  that work from the phone.
- **Goals:** send `/goal <what you want>` and Claude keeps working until it's done. A banner under the header shows
  the goal, with a Clear button (or send `/goal clear`).
- **Side questions:** send `/btw <question>` to ask about the session without changing the conversation — the answer
  comes back as an "off the record" card and nothing is added to Claude's history.
- **Steering:** a message you send while Claude is working reaches it at its next step, so you can correct course
  without waiting or interrupting (the button turns blue). With the box empty, the same button is ■ to stop Claude.
- **Quote and copy:** each reply has Copy and Quote buttons; or select part of it and tap Quote selection. Tap a
  quote to jump back to where it came from. "Worked for 2m · 14 tool calls" under a reply lists what Claude ran.
- **Steps:** the stacked-lines button at the top cycles how much you see on the way to each answer, live as it works:
  just the answers, or also Claude's words between tool calls, or also the tool calls themselves (the icon grows a
  line at each step). Tap "Worked for …" under a reply to open or close just that one.
- **Long messages:** once a message outgrows the box, it takes the whole screen; the ⤢ / ⤡ button in its corner
  switches by hand.
- **Formatting:** type markdown (`**bold**`, `*italic*`, `` `code` ``, `> quote`, lists) and the message box shows it
  as you type; your messages show it formatted too.
- **Attachments:** tap the paperclip in the empty message box to send photos or files; Claude gets them as files it
  can open (kept for 7 days). Photos show in your message.
- **Voice mode:** ⋯ → Voice mode in a session lets you talk to Claude hands-free: say your message, end with "send",
  and grovy reads the reply aloud, then listens again. Say "more", "repeat", "scratch that" or "voice off".
  Approvals are still a tap. Needs HTTPS and grovy open on screen; the speech recognition is your browser's
  (Google's on Chrome, Apple's on Safari).

## Approvals and questions

When Claude wants to run a command or edit a file, you see the full command or diff and tap Allow or Deny.
Questions Claude asks you show up as cards you answer with a tap. If you don't answer on the phone, Claude's
normal question in the terminal is still there.

## What Claude can show you

- **Math:** formulas Claude writes in LaTeX (`$x^2$`, `$$\sum_i x_i$$`) show as real math.
- **Widgets:** charts, checklists, diagrams, images, or buttons to pick from. A widget Claude got wrong shows as
  "Widget not shown" with the reason. `grovy help widget` lists them all.
- **Pages:** full HTML pages (reports, dashboards) that open full-screen. You can share a page on your network with
  a link; Claude can't.
- **Shared files:** Claude can hand you any file it made (a report, a CSV, a zip, a log) as a card with a Download
  button. The file isn't copied anywhere; grovy serves it straight from the project, just for you.
- **Live progress:** when Claude runs something long (a build, training, a batch job), its script can show a
  progress bar, notes or the latest output lines in the chat while it runs.

## Projects and git

- **Worktrees:** after you pick a project in ＋ → New session, choose where to start: the project itself, one of its
  git worktrees, or a new one (give it a name and a base branch; files listed in the project's `.worktreeinclude`,
  such as `.env`, are copied in). Sessions of one project are listed together, each marked with its worktree. *Remove
  a worktree…* tells you first what would be lost. New worktrees go where you say in `worktrees.json`
  ([customize](customize.md)).
- **Issues:** ＋ → New issue (or Alt+N) starts Claude on one small fix in a copy of the project of its own (a git
  worktree, on a new branch). Pick the project from a searchable, sortable list, then say what to fix in the same box as the
  message box — same formatting, you can attach files, and Ctrl/Cmd+Enter starts it. When it has committed,
  ⋯ → Finish issue shows the commits; one tap merges them into your main branch and cleans everything up. When Claude's
  answer sounds finished, a **Review · Finish issue** bar appears above the message box as a shortcut: Finish issue
  opens that same merge sheet, and Review fills the box with a prompt asking Claude to double-check its work first.
- **Report (for grovy itself):** press **Alt+R**, or hold two fingers on the screen for a moment, to paint over
  anything in grovy's own UI you don't like, add a line about what's wrong, and file it as an issue in your grovy
  repo; the agent gets a screenshot with your paint on it. It paints on top of what you were doing and leaves it untouched, so cancelling puts you right back.
- **New projects:** ＋ → New project (or Alt+P) makes a blank repository or clones one into `~/dev` and starts Claude in it.
  For a clone, you see first which of its files Claude would load (some can run commands) and say whether to trust it.
- **Git:** ⋯ → Git shows the session's repository as a graph of branches and commits; tap a commit for its files
  and diff. On a computer, a chip at the top says how your branch compares with the remote's main branch
  (`↑3 ↓1 origin/main`: 3 commits ahead, 1 behind, as of the last fetch); tap it for the graph. Branch names and commit hashes in Claude's replies are links to them, and a file path Claude mentions is
  a link too — tap it to read that file's current contents, or download it. When the current branch has commits that aren't on its
  remote yet, the top says how many, and **⬆ Push N commits** sends them (you see the list first and confirm). A branch
  that was never pushed goes to `origin` under the same name (never onto another branch). It never force-pushes: if
  someone else pushed meanwhile, it's refused and you pull first. **⟳ Fetch** brings the counts up to date (they're
  as of the last fetch, whose age it shows); when you're behind and have nothing of your own on top, **⬇ Pull N commits**
  brings them in (you see them first). If both sides moved on, **Ask Claude to rebase** puts that request in the box. A repository whose own settings could make a push run
  a program (or one whose remote is a folder on the same computer) has to be pushed from the terminal; the sheet says why.
- **Document notes:** ⋯ → Document notes opens a Markdown or LaTeX (`.tex`) file in the session's folder. You highlight
  a passage and leave a comment, reply, or clear it once it's handled. Ask Claude to "review NAME.tex and leave notes"
  and its notes appear beside the text as it writes them; your own notes just wait in the file until you ask Claude to
  look. LaTeX opens in a proper code pane — syntax highlighting and line numbers — and you can **edit** it right there:
  tap Edit, change it, Save, handy for a quick fix on your phone. If Claude or an Overleaf pull changed the file while
  you were editing, you're shown a diff of what saving would overwrite and choose what to keep — nothing is clobbered by
  surprise. A Markdown file you keep writing in your own editor. The notes live in a small file next to the document, kept out of
  `git status` by default. Best on a wide screen, where the notes sit beside the text.
- **Overleaf:** ⋯ → Overleaf syncs the session's folder with an Overleaf project over git. Clone your project once (its
  git URL is under Overleaf → Menu → Git) into the folder you start the session in, then Pull to bring down edits made
  in the browser and Push to send yours up. The sheet lists the project's `.tex` files — tap one to edit, comment on or
  review it in the document pane — then Push. grovy never sees your Overleaf token; it uses the login you already set up.
- **GitHub pull requests:** ⚙ → GitHub pull requests (or Alt+G) lists the PRs waiting on your review and the open PRs
  of your projects' GitHub repos; ⋯ → GitHub lists the session's repo's. Open one for its checks, description,
  reviews and diff; tap a line of the diff to comment on it. Your review is a draft until you post it — Approve,
  Comment or Request changes. **Ask Claude to review** starts a session at the PR's code, in a worktree of its own and in auto mode, and
  its Claude writes into that same draft (summary and line comments): you read it, change it and post it — Claude never
  posts. In that review session, a **#N** button at the top opens the PR, and once Claude is idle **Post review** and
  **Merge** sit above the message box, each opening the PR at that step. If the PR changes files Claude Code loads and can act on (`.claude/`, `.mcp.json`, `CLAUDE.md`), you're shown
  them first and asked. **Merge** offers the methods the repo allows (it remembers your last), warns about failing checks
  or a missing approval, and only merges the commit you were shown; **Merge when ready** lets GitHub merge it once the
  checks pass. After a merge your local copy of the base branch is fast-forwarded when that's safe, and the PR's review
  session closes (once Claude is idle). `#123` and PR links in Claude's replies open the PR. Needs the GitHub CLI
  (`gh`), logged in once with `gh auth login`; grovy never sees your token.
- **Links and colours:** web links in replies stand out, long addresses are shortened to their site, and colour
  codes such as `#3e5482` show a dot of the colour.

## Notifications

With [HTTPS](setup.md#https) on, ⚙ → Notifications on each phone lets you hear when a session needs you, finishes or
fails, even with grovy closed. The notification travels empty through your phone maker's push service; the phone
then fetches what happened from grovy itself. On iPhone, open grovy from the home screen first (Share → Add to
Home Screen).

## On a computer

On a wide screen, your sessions and pages stay in a sidebar beside the conversation, and menus open as dialogs.

- **Right-click** a session, a page, a message, a code block or the conversation for what you can do with it.
  Select text in a message for Quote and Copy. Shift+right-click gives the browser's own menu.
- **Keys:** Ctrl+Enter sends, Alt+↑/↓ switches session, Alt+S starts a new session, Esc closes, Tab reaches every button. Typing with nothing
  focused goes to the message box. Hover a button to see what it does and its shortcut; ⋯ → Settings → Keyboard
  shortcuts lists them all.

## Commands

```sh
grovy new api ~/src/api        # start Claude in a folder (also from the phone: ＋)
grovy ls                       # sessions and their state
grovy attach api               # the real terminal
grovy resume api               # continue an ended session
grovy rename api backend       # rename it
grovy kill api                 # stop it
grovy url                      # the phone link again (also on the phone: ⚙ → Login link)
grovy update                   # update grovy itself
grovy doctor                   # check that everything is in order
```

Everything else grovy can do is a command too, listed by `grovy help`:

```sh
grovy help                     # what grovy can do, by topic
grovy session list --json      # any command; --json for scripts
grovy call session.get '{"session": "api"}'
grovy watch session get api    # shown again each time it changes (--json: a JSON line each)
make | grovy stream new --name build.log   # prints an id: grovy stream get ID shows the output so far
grovy stream list                          # every stream kept, who made it; grovy stream remove --stream ID
grovy session list --where '_.state == "idle"'          # filters and watches take small twig functions
grovy watch session get api --map '_.session.state'     # a line only when its state changes
grovy notification list                                 # needs you / finished / failed, numbered
```

Scripts can do the same in Python with `grovy.call("session.list")`, `grovy.watch(...)` and `grovy.read(...)`.

### The shell

`grovy twig` with nothing after it is a small shell over these commands. Each result is kept as `$1`, `$2`, ...,
and you can work on it with twig:

```
twig› files list ~ --where '_.size > 1000000'      # big files in your home folder
twig› $1.map(_.name)                                # just their names
twig› files list ~/dev | _.filter(_.type == "dir") | len
twig› files find ~/dev --where '_.name.ends_with(".py")'   # everything below, a page at a time (next: --after)
twig› let big = $1                                  # a name for a value
twig› files get ~/notes.md                          # details, and its content as a stream
twig› follow $5                                     # print it (or a log as it grows)
twig› watch files list ~/Downloads                  # redraws when something changes; Ctrl-C to stop
twig› @pc files list ~                              # the same on another machine
twig› run [{cmd: "session.stop", args: {session: "t1"}}]   # run commands given as data (asks first if destructive)
twig› cd ~/dev                                      # relative paths are from here; pwd; files list alone lists it
twig› files list --where 'glob(_.name, "*.py") && _.size > bytes("1M")'
twig› files list --where '_.mtime > now - 3600'     # changed in the last hour (now: seconds, this computer's clock)
twig› files get ${dir}/notes.md                     # a value inside a word
twig› help files.list                               # any command's arguments; help twig: the language
twig› ? zebra                                       # search everything (search zebra does the same)
```

### Search

One search looks everywhere at once: sessions, what you and Claude said recently, commands, files by name (below
where you are; your home folder from the phone), processes, copies, web servers, pages, your other machines, and
whatever your plugins and extensions add. On the phone: ⋯ → **Search everything** (or Ctrl+/); tap a hit to open it.
In a terminal: `grovy search zebra crossing`, or `? zebra` in `grovy twig`. Add `--kind file` (or session, message,
command, process, page, ...) for one kind. If something couldn't be searched (it failed, took too long, or isn't
allowed), it says so under the hits. Sessions only find what their grants let them open, on this machine and on
your others. A hit's buttons name the command they run, and one that changes or removes something asks you first.

Files can be made, renamed and removed too. Nothing is ever overwritten unless you say so (`--no-if-absent`),
`files remove` asks first, and a link is renamed or removed itself, never what it points to:

```
twig› files new notes.md --text 'hello'             # or --dir for a folder
twig› files get notes.md
twig› files new copy.md --from $2.content           # a file's content (or any stream) into a new file
twig› files rename notes.md old/notes.md            # rename or move, on the same disk
twig› files remove old --recursive                  # asks first; says what it couldn't remove
```

The everyday tools have their shell names too (`help files` lists the commands behind them):

```
twig› grep TODO ~/dev --where '_.name.glob("*.py")'   # files line find; --ignore-case, --regex
twig› find ~/dev --where '_.size > bytes("1M") && _.mtime > now - duration("1d")'
twig› tail ~/app.log                                 # last 10 lines (head too; --tail 50); cat prints all of it
twig› sha256sum big.iso --expect 3f1a...            # match: true or false; md5sum, --algorithm sha512
twig› du ~/Downloads                                 # total and each child's share, biggest first
twig› diff old.conf new.conf | _.diff
twig› chmod +x run.sh                                # files set; touch: files set FILE --mtime now
twig› ln ../notes.md link.md                         # a symbolic link
```

A very big file to hash or folder to measure says so and how to run it as a job (`files hash new`, `files usage
new`), which goes on without you; `files job list` shows them.

Tab completes commands, options, session names and paths. It runs as your terminal, not as you: what only you may
decide stays on the phone (it says "waiting on your phone" when a call needs your OK there). `grovy twig -` reads
the lines from a file or a pipe instead (`--json`: one JSON line per result).

### Running programs

`grovy exec new PROGRAM ARGS...` runs a program as a job: it goes on if you close the terminal, and you can follow,
stop or check it from anywhere (`--machine pc`: on that computer). It's never a shell: for pipes and `*`, run
`sh -c '...'` yourself. With `--wait` it behaves like a normal command: output as it comes, Ctrl-C stops it, and its
exit status is grovy's.

```sh
grovy exec new --wait make test                       # output live; exit status = make's
grovy exec new --time_limit 600 ./long-job.sh         # answers at once; stopped after 10 minutes
grovy exec list                                       # yours: state, exit code
grovy exec stop ID                                    # TERM, then KILL if it's still there (--force: at once)
```

In `grovy twig`, `!` runs one in the shell's folder: `!ls -l`, `!sort < $3` (a file's or a program's output as its
input), `!make 2>&1`, `!./server.sh &` (in the background). Its result (`$N`) has `exit_code` and its output.
Sessions may run programs too, and a program can do anything you can: a session that may run programs has your full
power. So it is refused to a session in a container (that would escape it), to one you gave grants of its own unless
they allow `exec.new` by name, to rules a session made, and to other computers (only you run programs on a joined
PC). If grovy stops or restarts, programs it started are stopped and show `interrupted`.

### Copying files

`grovy transfer new FROM TO` copies a file or a folder (on another machine: `--machine pc`, both paths there). It
answers at once; the copy goes on even if you close the terminal or the phone:

```sh
grovy transfer new ~/data ~/backup/data              # --on_conflict skip / replace (default: fail, writing nothing)
grovy transfer list                                  # yours: state, bytes copied
grovy transfer new ~/a ~/b --wait                    # wait for it: exit status 0, or its error's
grovy watch transfer get ID                          # follow it: total stays "unknown" until the files are counted
grovy promise get RESULT --wait 600                  # wait for the end (RESULT: the "result" it gave)
grovy transfer cancel ID                             # what's copied stays; the file being written is removed
```

Each file appears whole or not at all, and a file that changes while it's copied fails rather than being half one
version. If grovy restarts in the middle, the transfer shows `interrupted` and isn't started again: run it again with
`--on_conflict skip`. A rule can tell you when one finishes:

```sh
grovy rule new --watch '{"cmd": "transfer.get", "args": {"transfer": "ID"}, "map": "_.state"}' \
  --fn 's => s == "done" ? [{cmd: "notification.new", args: {text: "copy done"}}] : []'
```

Between two machines, use `copy` in `grovy twig`: `copy ~/report.pdf pc:~/report.pdf`, `copy pc:/data/run3 ~/run3`
(a folder and everything in it), `--on-conflict skip` or `replace` as above. It shows its progress and passes the
files through your terminal, so it stops if you close it or press Ctrl-C: the file being copied then isn't left half
written, and the ones already copied stay. It copies files and folders (not links), at most 100 MB a file.

### Archives

Make, look into and extract archives (tar, tar.gz, tar.bz2, tar.xz, zip, or one file .gz/.bz2/.xz), as jobs like
copies:

```sh
grovy archive new ~/backup.tar.gz ~/notes ~/data    # one or more files and folders
grovy archive list ~/download.zip                    # what's inside, and anything it wouldn't extract
grovy archive open ~/download.zip ~/unpacked         # --on_conflict skip / replace (default: fail, placing nothing)
grovy archive job list                               # yours; grovy watch archive job get ID to follow one
```

Extracting is safe whatever the archive: nothing lands outside the folder, links that lead out and device files are
left out (the log says which), and it stops at 8 GB or 200,000 files and folders (`--max_bytes`, `--max_entries`)
or when the disk is nearly full. Everything is unpacked aside first and only put in place at the end: if it's
cancelled, damaged or grovy restarts, nothing is left behind (a cancel that comes while it is putting things in
place is too late: it finishes).

### Programs and the environment

```sh
grovy env get                       # host, user, OS, shell, PATH, clock and time zone (--machine pc: that one's)
grovy env program get python3       # which: what the name runs, and every match on PATH
grovy env var list                  # grovy's environment variables
```

This is grovy's own environment, the one it runs programs with. Values that may be secrets (tokens, keys) show
only on your phone; sessions and other machines see their names.

### Serving a folder

`grovy http server new FOLDER` serves a folder's files over HTTP (to preview a site Claude built, say). It answers
with the address once it listens, and keeps serving after you close the terminal, until you stop it:

```sh
grovy http server new ~/site                         # http://127.0.0.1:PORT/SECRET/ (--port 8000, --listing true for folder lists)
grovy http server list                               # yours: state, address, requests served
grovy watch http server get ID                       # follow it: serving, requests, the last error
grovy stream get REQUESTS --follow                   # one line per request (REQUESTS: the "requests" it gave)
grovy http server stop ID
```

Its address ends with a secret: whoever has the whole address can read what it serves, and nobody else (other
people logged in to the same computer included). It serves only what is inside the folder: never a symlink, never
a name starting with `.` (`.git`, `.env`, `.ssh`), never grovy's own files. It listens on this computer only;
making it reachable from other devices (`--bind 0.0.0.0`, then visit it by IP address) is yours alone: only the
phone can ask for it. Sessions may start one without asking you unless your grants say otherwise (see Grants). If grovy restarts, the server shows `interrupted` and isn't started again.

### Fetching URLs

`grovy http get URL` fetches a web page or API: it shows the status, the headers and, for a small text answer, the
text itself. `grovy http request send` does the same with any method and a body, and `grovy http download new` saves
a file as a job you can follow and cancel:

```sh
grovy http get https://example.com/                                  # status, headers, the text
grovy http request send https://api.example.com/x --method POST --json '{"a": 1}' --headers '{"Authorization": "Bearer T"}'
grovy http download new https://example.com/big.iso ~/Downloads/     # in the folder, under its own name
grovy watch http download get ID                                      # bytes so far, of how many
```

Certificates are always checked, nothing of grovy's (its login, its cookie) is ever sent, and a download appears only
once whole, never replacing a file unless you say `--no-if-absent`. Sessions can't reach this computer or your
local network (localhost, 192.168..., cloud metadata) unless your grants allow it, e.g.
`{"allow": ["http.*(loopback/127.0.0.1:8080)"]}` (see Grants); you and your terminal can. This only limits what
sessions reach through grovy: a session that can run programs (its own shell, or grovy's `exec`) reaches whatever
you can. For URLs, an allow-list (`http.get(https://api.example.com/**)`) is reliable; a deny on one
path is best effort.

An app that only speaks MCP can use the same commands as tools: `claude mcp add grovy -- grovy mcp` (off unless you
add it; grovy's own sessions don't need it).

### Rules

A rule runs commands when something changes, with the authority of whoever made it (never more, and never what only
you may do). Its function is a twig that returns the commands to run:

```sh
grovy rule new --name tidy --watch '{"cmd": "session.get", "args": {"session": "api"}, "map": "_.session.state"}' \
  --fn 's => s == "idle" ? [{cmd: "page.remove", args: {page: "api/draft"}}] : []'
```

`--stream notification` instead of `--watch` runs it on every notification, in order (`{n, session, kind, text}`).

⚙ → Rules lists them: pause, resume, remove, and each one's log. You're notified when a session makes one, when one
is paused (a loop, too many runs, or grovy couldn't record a run: resumed, it picks up the change it stopped at) and
when grovy stopped in the middle of one (it is never run again on its own).
A rule follows changes, not every step: a state that comes and goes between two looks can be missed.

### Machines

```sh
grovy machine list                 # this computer and the others it reaches: online, offline, last seen
grovy machine get                  # cpu, load, memory, disks, uptime ("unknown" where the system can't say)
grovy machine get --machine pc     # another machine's
grovy watch machine get            # a line when something moves by a step (cpu 5 points, disks 256 MB, ...)
grovy notification new "backup done"   # a notification of your own
```

A rule can warn you when a disk fills up, here or on another machine (`"machine": "pc"`), and when it can't tell:

```sh
grovy rule new --name disk --watch '{"cmd": "machine.get", "machine": "pc",
  "map": "match _.disks.any(d => d.free < 5000000000) { ok(v) => v ? \"low\" : \"fine\", err(e) => \"unreachable\", unknown => \"unknown\", none => \"unknown\" }"}' \
  --fn 's => s == "low" ? [{cmd: "notification.new", args: {text: "pc: disk almost full", kind: "error"}}] : []'
```

### Processes

What runs inside your sessions (each session's terminal and everything started from it), with how busy each is:

```sh
grovy taskmgr process list                                  # every session's processes
grovy taskmgr process list --session api --sort_by '-(_.cpu ?? 0)'
grovy watch taskmgr process list --map '_.filter(p => (p.cpu ?? 0) > 50).map(p => p.name)'   # busy ones only
grovy taskmgr process stop api/4242@1234567                 # SIGTERM; --force: SIGKILL if it's still there after 5 s
```

A process is named `SESSION/PID@START` (a bare pid works too), so a pid reused by another program is never mistaken
for the old one. Only processes in grovy's sessions are reachable, never grovy itself or the rest of the computer;
the process a session's terminal started (normally its Claude) is stopped with `grovy session stop`. A session
stopping another session's process asks you on the phone first, unless it started that session (from another
machine's session too). A command line (it may hold a password) is shown only on the phone, to its own session and
to the session that started it. CPU (percent of one core) and memory move in steps, so a watch only speaks up on a
real change; what the system doesn't say shows as unknown. Another machine's: `--machine pc`. Claude's own
background tasks are on the session's page as before.

### Grants

Sessions may run any of these commands except the ones only you may do: answering permissions, "type anyway", the
login link, restarting grovy, ⚙ settings, new projects and merging issues (`grovy help` marks them). To have them ask you on the phone
first (Allow once / Deny), or not at all, write `~/.config/grovy/grants.json`, in the style of Claude Code's
permission rules:

```json
{"ask": ["session.stop", "page.remove"], "deny": ["session.rename(prod*)"],
 "sessions": {"api": {"deny": ["session.*"]}}}
```

`self` is the session itself (`session.stop(self)`). One session can get its own rules when you start it:
`grovy new api ~/src/api --ask 'session.*' --strict` (`--strict`: deny what no rule allows). The top-level rules
apply to `grovy` commands typed in your own terminal too; requests waiting for your OK are answered on the phone.
They cover `grovy new/kill/resume/rename/forget` too (they run `session.new`, `session.stop`, ...), except while
grovyd isn't running: then those act on tmux directly. By default a session asks you before typing into, asking,
interrupting, updating, stopping, renaming or forgetting another session (allowed on itself and on sessions it started); messages a session sends show "from session …". A
session's own rules only ever narrow, and a session it starts gets no more than it has (claude's `--model` and
`--effort` only; other claude flags from the phone, or with grovyd stopped). Your terminal counts as "not you" here
too: `grovy new` there starts Claude only in a folder Claude trusts or the one you run it in (`cd` there first), and
says how when it refuses; a new session gets grovyd's environment (`PYTHONPATH` included), not your shell's. A typo
in grants.json refuses everything but the phone until you fix it (the error says where). A rule may carry a condition
(twig over the call): `{"rule": "page.remove", "when": "_.args.page.starts_with(\"api/\")"}`; when it can't be
decided, an allow rule doesn't apply and an ask or deny rule does. What you allow on the phone is for what it
showed: if that changed in between, you're asked again.

In a terminal, `grovy ls` is a coloured table (sessions waiting on you stand out). Piped into another command, or
with `NO_COLOR` set or `--plain`, it prints the plain columns scripts can read.

`grovy setup` also sets up tab completion in bash (commands, options, session names, `grovy session <TAB>`); for a shell without the
bash-completion package, add `eval "$(grovy completion bash)"` to `~/.bashrc`.

With [another computer](setup.md#another-computer) joined, these commands work on its sessions too (`pc:NAME`, or
`--machine pc` for any of them), and the palette offers the commands of the open session's computer.
