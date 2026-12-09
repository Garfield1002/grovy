<h1><img src="assets/logo.png" alt="" width="44" align="top" /> grovy</h1>

**Your Claude sessions, in any browser.**<br/>
<a href="#install">install</a> · <a href="docs/guide.md">guide</a> · <a href="docs/setup.md">setup</a> ·
<a href="docs/customize.md">make it yours</a> · <a href="docs/troubleshooting.md">troubleshooting</a>

<p align="center">
  <img src="docs/img/desktop.png" alt="grovy on a computer: sessions in a sidebar, a conversation with a chart, a published page and a live progress card" height="400" />
  &nbsp;
  <img src="docs/img/phone.png" alt="grovy on a phone: Claude asks to run a command, with Deny and Allow once" height="400" />
</p>

Your Claude sessions run on your computer, in tmux, exactly as if you had typed `claude`. grovy gives them a web
page you open on your phone (or any browser) over your home network or VPN. Nothing to install on the phone.

- **See every session at a glance:** working, idle or waiting on you, with context used and the last thing it did.
- **Approve from anywhere:** the full command or diff, then Allow or Deny. Nothing is approved without you, and the
  terminal's own question stays there. [safety →](docs/safety.md)
- **Talk to Claude:** queue messages while it works, steer it mid-task, follow its steps live, quote its replies,
  attach photos and files, run `/` skills, set a `/goal`, ask a `/btw` side question, or talk hands-free in voice mode.
  [guide →](docs/guide.md)
- **Rich answers:** tables, code, math, charts, checklists, and full HTML pages Claude publishes for you.
- **Start, resume and stop** sessions in any trusted folder, with the model you pick; continue or fork past conversations.
- **Worktrees:** start a session in any git worktree or make one (files like `.env` copied in), with a project's sessions listed together.
  [guide →](docs/guide.md)
- **Small fixes on the side:** an issue gets its own git worktree and branch, merged back in one tap.
- **Review a document together:** open a Markdown or LaTeX file Claude's working on, highlight a passage and leave notes (Claude reads yours and adds its own), and edit `.tex` right there.
- **Git:** the session's branches and commits as a graph; fetch, pull and push in one tap. [guide →](docs/guide.md#projects-and-git)
- **GitHub pull requests:** an inbox of PRs waiting on you; read the checks and diff, comment on lines, approve and merge from your phone, or have Claude draft the review for you to post. [guide →](docs/guide.md#projects-and-git)
- **Overleaf:** sync the session's folder with an Overleaf project over git — Pull and Push from your phone, edit and review the `.tex` files; your token stays with git, never grovy.
- **Several machines, one page:** your PC's sessions next to your server's, over SSH, no open port.
  [another computer →](docs/setup.md#another-computer)
- **Notifications** when a session needs you, finishes or fails.
- **Stays current:** a daily check tells you under ⚙ when there's a newer grovy release (opt out, or track your own fork).
- **Task manager:** what runs in each session, with CPU and memory, live; stop a stuck process from your phone. [guide →](docs/guide.md#processes)
- **Scriptable:** every action is a command, for you, your scripts and Claude alike: `grovy help`. [guide →](docs/guide.md#commands)
- **A shell:** `grovy twig` runs commands, keeps their results and lets you filter, watch and act on them, here or on another machine, and copies files between machines. [guide →](docs/guide.md#the-shell)
- **File tools:** grep, find, du, diff, hashes, head/tail, chmod and links, as commands with their shell names in `grovy twig`. [guide →](docs/guide.md#the-shell)
- **Files:** list, read, make, rename and remove files on any of your machines, never overwriting by surprise. [guide →](docs/guide.md#the-shell)
- **Search:** one search over sessions, messages, commands, files, processes, pages and your other machines, and whatever plugins add: `grovy search WORDS`, or ⋯ → Search everything. [guide →](docs/guide.md#search)
- **Rules:** run commands when something changes, e.g. when a session goes idle. [guide →](docs/guide.md#rules)
- **Machines:** each computer's CPU, memory and disks, and which ones are online; a rule can warn you when a disk fills up. [guide →](docs/guide.md#machines)
- **Run programs as jobs:** start one, close the terminal, follow its output, stop it, or wait for it like a normal command (`!make` in the shell). [guide →](docs/guide.md#running-programs)
- **Copy files as jobs:** start a copy, close the terminal, follow or cancel it from anywhere. [guide →](docs/guide.md#copying-files)
- **Archives:** make, list and safely extract tar, zip and gz archives as jobs. [guide →](docs/guide.md#archives)
- **Programs:** which program a name runs, the host, OS, PATH and clock of any of your machines. [guide →](docs/guide.md#programs-and-the-environment)
- **Fetch URLs:** requests and downloads (as jobs) with checked certificates; sessions reach your own network only if your grants say so. [guide →](docs/guide.md#fetching-urls)
- **Serve a folder:** a local web server for a folder at a secret address (no symlinks, no dotfiles), followed and stopped like any job; only you can open it to other devices. [guide →](docs/guide.md#serving-a-folder)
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
grovy attach api           # the real terminal (detach: Ctrl-b d)
```

**One thing to know:** Claude asks whether you trust a folder the first time it runs there, and grovy can't see a
session until that's answered. Run `claude` once in a new project on the computer first.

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
