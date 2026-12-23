# Using grovy

[← README](../README.md)

Each Claude session runs on your computer, in its own tmux session, and grovy shows everything on a phone-friendly
page. A session runs in one of two ways, chosen when you start it (＋ → New session → **Runs as**):

- **SDK** (the default): Claude runs without a terminal, driven by grovy. You use it from the page or phone only: there is
  nothing to `grovy attach` to. Same Claude, login and settings.
- **Terminal:** the real Claude Code in tmux, exactly as if you had typed `claude`. `grovy attach NAME` puts you in it
  (detach with Ctrl-b d). From the command line: `grovy new --tui NAME FOLDER`. Pick it when you want to sit at the terminal too.

A session keeps its way of running for good (resume, update and Rewind keep it); a Terminal session shows "· terminal"
in the list. In an SDK session, **fast mode** can't be switched on, and a few terminal-only commands (`/resume`, `/rename`,
`/permissions`, `/plugin`, ...) answer with the grovy way to do it instead.

## Sessions

**Using multiple Claude accounts.** Grovy uses Claude Code's own folders. The default is
`~/.claude` (or your existing `CLAUDE_CONFIG_DIR`). To add `~/.claude-work`, run
`grovy account work` or `CLAUDE_CONFIG_DIR="$HOME/.claude-work" claude auth login`.
The picker lists existing `~/.claude-ALIAS` directories, including ones that still need sign-in.
In **New session**, choose the account and project. A session remembers its account on resume.
To transfer a conversation, select the source account, expand **Continue a conversation**,
pick the conversation and choose **Copy and continue** for the other account. This starts a new
session with a copy of the saved transcript. The original stays in place. Files, credentials,
and settings stay where they are. Both accounts use the same list of trusted folders.

- **The list:** every session with live status (working, idle, needs you), context used, and the last activity.
- **Start, resume, rename, stop:** ＋ starts something — a session in any trusted folder (or continue or fork a past
  conversation there), a quick issue, or a new project. The folder list has a search box and a Recent ⇄ A–Z sort, so
  it stays quick with many projects. ⚙ holds grovy's own settings, and **Help** — short in-app guides to grovy's
  features, starting with the issue loop. ⋯ on a session pins it to the top of the list
  (marked with a small pin), renames or stops it; an ended session can be resumed later.
  ⚙ → **Group sessions by folder** puts a header per project folder above its sessions (tap it to fold them);
  **List sessions flat** undoes it. It is a per-device setting.
  The small ⟲ after the time on a message you sent (or **Rewind to here** when you right-click it) starts a new session from the conversation as it was before that
  message and gives you the message back to edit. The old session stays as it is, and files are not restored.
  To stop idle sessions automatically, switch on Idle in ⚙ → Extensions (see [customize](customize.md)). With other machines, ⚙ → Machines → NAME sets Idle and the default model of each one.
- **Command palette:** ⚡ on the session list (⋯ → Search commands in a session), or `Ctrl`/`⌘`+`K` on a keyboard,
  opens one searchable list of everything you can do here plus a jump to any session or page — start typing and press Enter.
  *Restart grovy* there reloads grovy's daemon (after you change grovy itself); your sessions keep running.
- **Usage limits:** with a Claude subscription, a button at the top shows how much of your 5-hour and weekly usage is
  used (the disc turns amber, then red, as it fills); tap it for the numbers and when they reset. It appears after
  Claude's first reply, and a figure disappears once its window has reset until Claude reports again.
- **Background work:** subagents and commands Claude left running show as "idle · 2 running"; tap the strip above
  the message box to see each one, how long it has run and what it is doing.
- **Model, effort and permissions (SDK sessions):** ⋯ → Model and permissions changes the model (from the next
  message), the effort and the permission mode (default, accept edits, plan, auto) of a running session; a quiet line above the
  message box always shows its mode, model and effort.
- **Model:** ⚙ → Model picks the Claude model new sessions start with (Opus 5.6, Sonnet 5.6, … or any name `claude
  --model` takes), or leaves it to your Claude Code settings. *New session* can pick another for one session. A
  running session switches on ⋯ → Update session.
- **Updating a session:** after `grovy update`, sessions that need it show a yellow **!** in the list and on ⋯.
  ⋯ → Update session gives one the newest grovy (Claude restarts and resumes the same conversation). Some features
  below need it on older sessions.
- **Up to date?** grovy checks GitHub once a day for a newer release and shows it under ⚙ ("Update available", or
  "Check for updates" to look now). To update, run `grovy update`. Turn the check off with `GROVY_UPDATE_CHECK=off`,
  or point it at your own fork with `GROVY_UPDATE_REPO=owner/repo`.

## Talking to Claude

- **Chat:** Claude's replies, rendered properly (tables, code, lists), plus what's happening now.
- **Messages:** type to Claude; messages wait in a queue while Claude is busy. `/` lists the skills and commands
  that work from the phone. An SDK session takes every command Claude lists (`/context`, `/usage`, `/mcp`, skills...), and
  the output of the built-in ones shows as a reply.
- **Goals:** send `/goal <what you want>` and Claude keeps working until it's done. A banner under the header shows
  the goal, with a Clear button (or send `/goal clear`).
- **Side questions:** send `/btw <question>` to ask about the session without changing the conversation — the answer
  comes back as an "off the record" card and nothing is added to Claude's history.
- **Steering:** a message you send while Claude is working reaches it at its next step, so you can correct course
  without waiting or interrupting (the button turns blue). With the box empty, the same button is ■ to stop Claude.
- **Withdraw:** in an SDK session, a message that says "delivered" but that Claude hasn't read yet (it reads it at
  its next step, which can be a while in a long turn) has a **withdraw** link. If Claude read it meanwhile, you're told
  so and nothing changes.
- **Quote and copy:** each reply has Copy and Quote buttons; or select part of it and tap Quote selection. Tap a
  quote to jump back to where it came from. "Worked for 2m · 14 tool calls" above a reply lists what Claude ran.
- **Steps:** the stacked-lines button at the top cycles how much you see on the way to each answer, live as it works:
  just the answers, or also Claude's words between tool calls, or also the tool calls themselves (the icon grows a
  line at each step). Tap "Worked for …" above a reply to open or close just that one. A very long turn shows its
  latest 100 steps ("N earlier steps not shown"). While a tool runs, the line under the chat reads like
  "7:09 · turn 106:52" (that call's time, then the whole turn's); tap the tool's name there to see the whole command.
- **Long messages:** once a message outgrows the box, it takes the whole screen; the ⤢ / ⤡ button in its corner
  switches by hand.
- **Formatting:** type markdown (`**bold**`, `*italic*`, `` `code` ``, `> quote`, lists) and the message box shows it
  as you type; your messages show it formatted too.
- **Attachments:** tap the paperclip in the message box (or paste a copied picture) to send photos or files; Claude gets them as files it
  can open (kept for 7 days). Photos show in your message.
- **Voice mode:** ⋯ → Voice mode in a session lets you talk to Claude hands-free: say your message, end with "send",
  and grovy reads the reply aloud, then listens again. Say "more", "repeat", "scratch that" or "voice off".
  Approvals are still a tap. Needs HTTPS and grovy open on screen; the speech recognition is your browser's
  (Google's on Chrome, Apple's on Safari).

## Approvals and questions

When Claude wants to run a command or edit a file, you see the full command or diff and tap Allow or Deny.
Questions Claude asks you show up as cards you answer with a tap. In a Terminal session, if you don't answer on the
phone, Claude's normal question in the terminal is still there; in an SDK session the card simply waits for you, as long as it takes,
and a "Why:" line says why Claude is asking, when it says.

When Claude finishes a plan (plan mode), you get a "Claude's plan" card with the plan to read. Tap Approve (auto mode, or
review each edit) to let it go ahead, or Reject, add what should change, and Claude revises the plan. Select part of the
plan and tap Quote to put it in the Reject box.

## What Claude can show you

- **Math:** formulas Claude writes in LaTeX (`$x^2$`, `$$\sum_i x_i$$`) show as real math.
- **Widgets:** charts, checklists, diagrams, images, or buttons to pick from.
- **Pages:** full HTML pages (reports, dashboards) that open full-screen. You can share a page on your network with
  a link; Claude can't.
- **Shared files:** Claude can hand you any file it made (a report, a CSV, a zip, a log) as a card with a Download
  button. The file isn't copied anywhere; grovy serves it straight from the project, just for you.
- **Live progress:** when Claude runs something long (a build, training, a batch job), its script can show a
  progress bar, notes or the latest output lines in the chat while it runs.

## Projects and git

- **Worktrees:** after you pick a project in ＋ → New session, choose where to start: the project itself, one of its
  git worktrees, or a new one (give it a name and a base branch; files listed in the project's `.worktreeinclude`,
  such as `.env`, are copied in); this works on other machines too. Sessions of one project are listed together, each marked with its worktree. *Remove
  a worktree…* tells you first what would be lost. New worktrees go where you say in `worktrees.json`
  ([customize](customize.md)).
- **Issues:** ＋ → New issue (or Alt+N) starts Claude on one small fix in a copy of the project of its own (a git
  worktree, on a new branch). Pick the project from a searchable, sortable list, then say what to fix in the same box as the
  message box — same formatting, you can attach files, and Ctrl/Cmd+Enter starts it. When it has committed,
  ⋯ → Finish issue shows the commits; one tap merges them into your main branch and cleans everything up. When Claude's
  answer sounds finished, a **Review · Finish issue** bar appears above the message box as a shortcut: Finish issue
  opens that same merge sheet, and Review fills the box with a prompt asking Claude to double-check its work first.
  With several machines connected the sheet asks which one to start it on.
- **Report (for grovy itself):** press **Alt+R**, or hold two fingers on the screen for a moment, to paint over
  anything in grovy's own UI you don't like, add a line about what's wrong, and file it as an issue in your grovy
  repo; the agent gets a screenshot with your paint on it. It paints on top of what you were doing and leaves it untouched, so cancelling puts you right back. With several machines, you pick the one whose grovy repo it is filed in.
- **New projects:** ＋ → New project (or Alt+P) makes a blank repository or clones one into `~/dev` and starts Claude in it.
  For a clone, you see first which of its files Claude would load (some can run commands) and say whether to trust it.
  With several machines connected you choose which one makes it.
- **Git:** ⋯ → Git shows the session's repository as a graph of branches and commits (by default your branch, its
  remote branch, the main branch and the tags; the menu on the sheet switches to all branches or one); tap a commit for its files
  and diff. On a computer, a chip at the top says how your branch compares with the remote's main branch
  (`↑3 ↓1 origin/main`: 3 commits ahead, 1 behind, as of the last fetch); tap it for the graph. Branch names and commit hashes in Claude's replies are links to them, and a file path Claude mentions is
  a link too — tap it to read that file's current contents, or download it. When the current branch has commits that aren't on its
  remote yet, the top says how many, and **⬆ Push N commits** sends them (you see the list first and confirm). A branch
  that was never pushed goes to `origin` under the same name (never onto another branch). It never force-pushes: if
  someone else pushed meanwhile, it's refused and you pull first. The Fetch button shows the age of the last fetch.
  If both sides moved on, **Ask Claude to rebase** puts that request in the box. A repository whose own settings could make a push run
  a program (or one whose remote is a folder on the same computer) has to be pushed from the terminal; the sheet says why.
  Under the header, **Fetch**, **Fetch & prune**, **Pull** and **Update main** do what the names say. Fetch runs
  at once; Pull (fast-forward only, never a merge, and only while Claude is idle) and Update main (brings your local
  main up to date without switching to it) ask first.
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
  of your projects' GitHub repos; ⋯ → GitHub lists the session's repo's. With several
  computers (a gateway, or a trunk with runners) the list gathers every computer's, named by computer. Open one for its checks, description,
  reviews and diff; tap a line of the diff to comment on it, or drag over the line numbers (with a mouse) to comment on several lines — on a touch screen, tap **More lines** in the comment box, then the other end. Your review is a draft until you post it — Approve,
  Comment or Request changes — (tap ✎ on a draft comment to rewrite it first) or **Send to Claude**, which sends the summary and line comments to the session you opened the PR from (and takes them out of the draft) so Claude can act on them (if that session has ended, it is resumed first). **Ask Claude to review** starts a session at the PR's code, in a worktree of its own and in auto mode, and
  its Claude writes into that same draft (summary and line comments): you read it, change it and post it — Claude never
  posts. In that review session, once Claude is idle, **Post review** and
  **Merge** sit above the message box, each opening the PR at that step. If the PR changes files Claude Code loads and can act on (`.claude/`, `.mcp.json`, `CLAUDE.md`), you're shown
  them first and asked. **Merge** offers the methods the repo allows (it remembers your last), warns about failing checks
  or a missing approval, and only merges the commit you were shown; **Merge when ready** lets GitHub merge it once the
  checks pass. After a merge your local copy of the base branch is fast-forwarded when that's safe, and the PR's review
  session closes (once Claude is idle). `#123` and PR links in Claude's replies open the PR. Needs the GitHub CLI
  (`gh`), logged in once with `gh auth login`; grovy never sees your token.
  When the session's branch has a PR (also one opened from your fork), a small `#123` badge beside "idle" shows its
  state — draft, open, merge conflicts, failing checks, merged or closed — and tapping it opens that PR here (Ctrl- or ⌘-click opens it on GitHub instead).
  A session remembers an open PR: switch to another session and back and it is still open. On a computer, a PR can go full screen (⤢) or open in a tab of its own (↗; its **Send to Claude** still goes to the session you opened it from), and its diff can be **Split** side by side; files you fold stay folded until a new commit changes them; it is
  coloured by language. A draft PR has **Ready for review** instead of Merge. Descriptions and comments are shown formatted, including
  collapsible sections.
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
grovy new api ~/src/api        # start Claude in a folder (also from the phone: ＋); add --tui for a Terminal session
grovy ls                       # sessions and their state
grovy attach api               # the real terminal (Terminal sessions only)
grovy resume api               # continue an ended session
grovy rename api backend       # rename it
grovy kill api                 # stop it
grovy url                      # the phone link again (also on the phone: ⚙ → Login link)
grovy update                   # update grovy itself
grovy doctor                   # check that everything is in order
```

In a terminal, `grovy ls` is a coloured table (sessions waiting on you stand out). Piped into another command, or
with `NO_COLOR` set or `--plain`, it prints the plain columns scripts can read.

`grovy setup` also sets up tab completion in bash (commands, options, session names); for a shell without the
bash-completion package, add `eval "$(grovy completion bash)"` to `~/.bashrc`.

With [another computer](setup.md#another-computer) joined, these commands work on its sessions too.

`grovy config` lists this computer's settings (idle timeout, default model); `grovy config idle.minutes 45` changes
one, and `grovy config pc:` does the same on a joined computer, with no phone needed. It is the way to look at a
computer you only reach over ssh.
