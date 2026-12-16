<h1><img src="assets/logo.png" alt="" width="44" align="top" /> grovy</h1>

**Your Claude sessions, in any browser.**<br/>
<a href="#install">install</a> · <a href="docs/guide.md">guide</a> · <a href="docs/setup.md">setup</a> ·
<a href="docs/customize.md">make it yours</a> · <a href="docs/troubleshooting.md">troubleshooting</a>

<p align="center">
  <img src="docs/img/desktop.png" alt="grovy on a computer: sessions in a sidebar, a conversation with a chart, a published page and a live progress card" height="400" />
  &nbsp;
  <img src="docs/img/phone.png" alt="grovy on a phone: Claude asks to run a command, with Deny and Allow once" height="400" />
</p>

Your Claude sessions run on your computer, driven by grovy (or, if you prefer, as the real Claude Code terminal in tmux). grovy
gives them a web page you open on your phone (or any browser) over your home network or VPN. Nothing to install on the phone.

- **See every session at a glance:** working, idle or waiting on you, with context used and the last thing it did.
- **Approve from anywhere:** the full command or diff, then Allow or Deny; Claude's plans too, with Approve or Reject
  and what to change. Nothing is approved without you, and the terminal's own question stays there. [safety →](docs/safety.md)
- **Talk to Claude:** queue messages while it works, steer it mid-task, follow its steps live, quote its replies,
  attach photos and files, run `/` skills, set a `/goal`, ask a `/btw` side question, or talk hands-free in voice mode.
  [guide →](docs/guide.md)
- **Rich answers:** tables, code, math, charts, checklists, and full HTML pages Claude publishes for you.
- **Start, resume and stop** sessions in any trusted folder, with the model you pick; continue or fork past conversations.
- **Two ways to run:** *SDK* (the default: web and phone only) or *Terminal* (the real Claude Code you can `grovy attach` to).
  Change model, effort and permission mode from the page. [guide →](docs/guide.md#sessions)
- **Rewind:** start a new session from the conversation as it was before any of your messages ([guide](docs/guide.md)).
- **Unread:** a blue dot on sessions with news you haven't looked at, on every machine and device ([guide](docs/customize.md)).
- **Idle** (optional, off by default): stop sessions that have sat idle for a while ([guide](docs/customize.md)).
- **Worktrees:** start a session in any git worktree or make one (files like `.env` copied in), with a project's sessions listed together.
  [guide →](docs/guide.md)
- **Small fixes on the side:** an issue gets its own git worktree and branch, merged back in one tap.
- **Review a document together:** open a Markdown or LaTeX file Claude's working on, highlight a passage and leave notes (Claude reads yours and adds its own), and edit `.tex` right there.
- **Git:** the session's branches and commits as a graph, and how many commits are waiting to be pushed, pushed in one tap; fetch and fast-forward pull from the same sheet. [guide →](docs/guide.md#projects-and-git)
- **PR badge:** a badge beside a session's status shows its branch's PR and state; tap it to open the PR. [guide →](docs/guide.md#projects-and-git)
- **GitHub pull requests:** an inbox of PRs waiting on you; read the checks and diff, comment on lines, approve and merge from your phone, or have Claude draft the review for you to post. [guide →](docs/guide.md#projects-and-git)
- **Overleaf:** sync the session's folder with an Overleaf project over git — Pull and Push from your phone, edit and review the `.tex` files; your token stays with git, never grovy.
- **Gateway:** a tiny server that only shows your other machines' sessions, with no tmux or Claude Code on it.
  [gateway →](docs/setup.md#a-gateway)
- **Several machines, one page:** your PC's sessions next to your server's, over SSH, no open port.
  [another computer →](docs/setup.md#another-computer)
- **Notifications** when a session needs you, finishes or fails.
- **Stays current:** a daily check tells you under ⚙ when there's a newer grovy release (opt out, or track your own fork).
- **Desktop too:** a sidebar, right-click menus, a command palette (`Ctrl`/`⌘`+`K`) and keyboard shortcuts on a wide screen.
- **Yours to change:** plain Python and one HTML file, no dependencies, nothing to build. Pick a theme or restyle it, add buttons
  and widgets, or ask Claude to change grovy from inside grovy — paint over anything you dislike (Alt+R) to fire off a
  fix. [make it yours →](docs/customize.md)

## Install

You need Linux (or macOS), Python 3.11+, tmux, and Claude Code signed in.

```sh
git clone https://github.com/Garfield1002/grovy ~/grovy && ~/grovy/grovy setup
```

Setup asks a few questions, shows what it will change, installs grovy as a background service, and ends with a QR
code: scan it once on each device to log in. [setup in detail →](docs/setup.md)

Then start Claude from the phone (＋) or the computer:

```sh
grovy new api ~/src/api    # start Claude in a folder
grovy ls                   # sessions and their state
grovy new --tui api2 ~/src/api   # a Terminal session instead
grovy attach api2          # its real terminal (detach: Ctrl-b d)
```

**One thing to know:** grovy only starts sessions in folders you trust. `grovy new` asks (or take `--trust`); the phone
lists trusted folders only. A Terminal session also needs Claude's own trust question answered once (`claude` in the folder).

## Docs

- [Guide](docs/guide.md): everything you can do from the phone and the computer, and all the commands
- [Setup](docs/setup.md): install options, HTTPS, updating, another computer, uninstalling
- [Make it yours](docs/customize.md): looks, extensions, your own buttons, widgets and plugins
- [Safety](docs/safety.md): who can see what, and what Claude can and can't do through grovy
- [Troubleshooting](docs/troubleshooting.md)

## Development

How it works, the security model, failure modes and tests: [`docs/DESIGN.md`](docs/DESIGN.md). Rules for changing
grovy, for people and for Claude: [`CLAUDE.md`](CLAUDE.md).

```sh
python3 -m unittest discover -s tests    # ~2 min, no API key needed
```
