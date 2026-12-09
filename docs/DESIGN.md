# grovy: design and internals

For people changing grovy (and Claude sessions doing it: see `CLAUDE.md`). Users: see `README.md` and the guides it links to.

```
claude ──hooks──► grovy hook NAME ──unix socket──► grovyd ──HTTP+SSE──► phone
   ▲                                               │
   └───────────── tmux paste-buffer ◄──────────────┘  (prompts typed only when known safe)
```

| file | what |
|---|---|
| `grovy` / `grovy.py` | the `grovy` command, and the library scripts get with `import grovy` |
| `grovyd.py` | the daemon: HTTP API + SSE for the browser, Unix socket for hooks and the CLI |
| `extensions/` | built-in extensions of the page, written against `window.grovy` like a user's `custom.js` (see "Making it yours") |
| `grovylib/` | the rest, one file per topic (CLI, hook adapter, tmux, registry, and the daemon's `Store`, assembled from one class per feature); `grovylib/__init__.py` maps it |
| `index.html` | the whole UI (vanilla JS, no innerHTML); a map of its parts opens its script |
| `sw.js` | the service worker, served at `/sw.js`: shows push notifications and opens their session; caches nothing |
| `plugins/` | built-in daemon plugins (`git.py`, `push.py`, `github.py`, ...), written against the plugin `Api` like a user's own |
| `themes/` | built-in themes for ⚙ → Theme (`nature.css`), CSS like a user's own (see "Making it yours") |
| `tests/` (`test_state`/`perms`/`prompts`/`sessions`/`cli`/`plugins`/`http`/`frontend`.py, `test_peers.py`; shared bootstrap in `tests/_base.py`) | unit + tmux integration tests (`python3 -m unittest discover -s tests`) |
| `examples/` | systemd unit, Telegram notify script, the generated hook config |
| `assets/` | icon sizes and the home-screen backdrop, from [grove](https://github.com/Garfield1002/grove), served without the token from an allowlist (`ASSETS` in `grovyd.py`); `logo.png` is only for the README, not served |

> **Renamed from `ccs`.** On first run, `~/.local/state/ccs` moves to `~/.local/state/grovy`, and a symlink is
> left behind for sessions started before the rename. `CCS_*` environment variables are still accepted.
> Phones logged in with the old cookie stay logged in, and records written before the rename still load. (The
> `ccs`/`ccs.py` command aliases were removed once no session started before the rename was left.)

## Session settings and context

`grovy new` (and the phone) writes a per-session settings file (`$STATE/hooks/NAME.json`, see
`examples/claude-hooks.json`) and starts `claude --settings THAT_FILE`. Hook arrays from `--settings` are *merged*
with the user's settings, so existing hooks keep working. Claude processes not started by grovy are unaffected.
The SessionStart hook adds a **generated hint** of one paragraph (`claude.session_hint`, about 550 characters, ~135
tokens; the old `WIDGET_GUIDE` was about 4000 characters) as `additionalContext`, followed by the user's own
`~/.config/grovy/instructions.md` if there is one (see "Making it yours"). The hint says the phone renders Markdown,
LaTeX and ```` ```widget ```` blocks, names the widget types (the registry, see "Widgets"; at most 12, then "…") and
grovy's nouns (at most 8, in a fixed order, then "…"), and points at `grovy help` and `grovy help widget TYPE`. Three
fixed clauses stay up front because they matter before Claude would think to look: the terminal shows a widget's raw
JSON (say key facts in text too), `choices`/`form` only prefill the message box, and a `.md`/`.tex` file it is asked to
review or comment on is not to be edited (`grovy help doc`). Only
names are generated, so a plugin or a user's widget file can't add words of its own. It is built in the hook process
from files alone: the widget files, and `$STATE/hint.json`, the nouns grovyd writes once its plugins are loaded (no
file yet: `session, page, stream, rule`). Those files, `instructions.md` and the widget files are read without ever
blocking (`widgets.read_regular`: `O_NONBLOCK`, a regular file only, capped), so a FIFO in their place can't hang
every hook. When `grovy` on `PATH` isn't this checkout, the hint gives its full path once, and the topics write it
wherever they show a command. Everything the old guide said is on demand instead: each command's own doc (`grovy help NOUN.VERB`), the
widget types (`grovy help widget [TYPE]`) and four topics for what isn't a command (`grovylib/helptopics.py`:
`widget`, writing replies for the phone; `live`, live cards from scripts; `page`, making a page; `doc`, notes on the
user's documents), listed at the end of `grovy help` and printed without the daemon. Describe, don't prescribe: they
say what grovy can do, not when Claude must use it.

**Model.** ⚙ → *Model* picks the model grovy starts sessions with on this machine: `claude --model NAME`, from a short
list (`claude.MODELS`, full ids, so a stale `"model": "opus"` alias in the user's settings can't pick an older one) or
any name typed in (`claude.MODEL_RE`: never starting with `-`, so it can't become a flag), or none for Claude Code's
own choice. `GET`/`POST /api/model` read and save it to `model.json` in the state dir (under a lock), for every device.
`sessions.start_session` adds it to the command line (`claude.model_args`) without remembering it in the registry's
`args`, so a resume or ⋯ → Update session starts with whatever the default is then; this covers the phone, `grovy
new`, issues and new projects alike. *New session* also has a Model select (`POST /api/sessions {model}`) for one
session: that `--model` is remembered with the session's args and wins over the default, as does a `--model` given
to `grovy new`. Side questions (`sidequery.run`, its own `claude -p`) take the default too, not a session's own
pick. A peer's sessions use the peer's own default (the select offers the hub's list, and only "Default" by
name). `/model` typed in the terminal changes a running session until it restarts.

## Network access and the token

The daemon binds to **127.0.0.1 by default**. To reach it from the phone, bind it to the
machine's VPN address, never `0.0.0.0` on a machine with a public interface:

```sh
GROVY_BIND=100.101.102.103 grovy serve        # or 0.0.0.0 for every interface
grovy url                                   # prints http://ADDR:7333/?token=... : open it once on the phone
```

`grovy setup` ends by printing that same link as a **QR code** to scan with the phone's camera, rather than the
long token URL (`grovylib/qr.py`, a small stdlib-only byte-mode encoder, drawn with half-block characters and
explicit black/white colours so it scans in any terminal theme); `grovy url` still prints the link as text to copy.

**A token is always required, loopback included**, because other local users and DNS-rebinding web pages can
reach 127.0.0.1 too. It's generated once into `$STATE/token` (mode 0600). `GROVY_TOKEN` overrides it. Opening the `grovy url` link sets an HttpOnly, SameSite=Lax
cookie for a year. (Lax, not Strict: a standalone PWA launched from the phone's home screen is a top-level
navigation the browser counts as cross-site, and Strict withholds the cookie there, so every cold launch landed
back on the login page. CSRF is covered without Strict — actions are POST, guarded by the forced CORS preflight and
the Origin check, and GET API routes need the `X-Grovy` header a navigation can't set.) Without it the page shows "login needed" and the API returns 401. That page also has a field to
paste the login link (or the token) into, a plain GET form to `/?token=`, since grovy added to an iPhone's home screen
keeps cookies of its own and has no address bar to open the link in. A token in a URL is never written to the log. To rotate the token, delete the
file and restart the daemon. ⚙ → Login link (on the session list only, not inside a session) shows the same link for the address the page was opened
on: the cookie is HttpOnly, so the page asks `POST /api/login-link`, which returns the token only to a logged-in,
same-origin JSON request (a cross-site page can't send one). A script injected into the page could read the token
that way; the strict script CSP is what prevents that. `GROVY_AUTH=off` temporarily accepts requests without a token while still setting the
cookie from the link. That's useful for enrolling a phone whose only way to see the link is the grovy page itself.
Without HTTPS (below) the token protects against other peers on the network, not an on-path observer; the VPN
provides the encryption. Cookies aren't isolated by port, so another web service on the same host name/IP that your phone visits
would also receive the cookie. Only browse services there that you trust.

**Host check:** requests are accepted only when the `Host` header is an IP address, `localhost`, or this machine's
host name. That defeats DNS rebinding, where a malicious page reaches the daemon through its own domain name. To use
another name, such as a MagicDNS name, add it to `GROVY_HOSTS` (comma-separated). Hook ingestion is **never** on the network: it uses a Unix socket with mode 0600 in the state directory.

"Add to Home Screen" on the phone gives it an app-like icon.

## HTTPS (optional)

Off by default; plain HTTP is unchanged. The daemon serves HTTPS on the same port when it has a certificate:
`GROVY_TLS_CERT` + `GROVY_TLS_KEY` (your own, e.g. Let's Encrypt), else `$STATE/tls/server.pem` (certificate and key
in one file, so replacing it is atomic) if `grovy tls init` made one. `GROVY_TLS=off` ignores both. A certificate
that is there but doesn't load stops the daemon at start (it never falls back to HTTP silently); a key with a
passphrase is refused, never prompted for. The reconcile loop (10s) reloads it when its files change
(`HttpServer.reload_tls`, a new `SSLContext` swapped in whole); a broken new file keeps the previous one. With HTTPS
the login cookie is `__Secure-grovy_token` (`Secure`), and the plain `grovy_token` is deleted, also when the page
loads for a phone that logged in over plain HTTP (it would otherwise keep sending it in the clear to the old
`http://` address). A different name because a browser won't let `http://` overwrite a Secure cookie of the same
name: turning HTTPS off again would lock phones out until they cleared the site's data. Every token cookie (and a Bearer header) a request carries is tried, not only the first (`_authed`): cookies ignore the port, so a page served on this host (another local server, `http.server`) could set a junk `grovy_token` with a longer Path, which the browser sends first, and lock you out (cookie tossing); a junk one alone never gets in. Links (`grovy url`, `status`) say
`https`, and `status` reports which certificate is served.

`grovy tls init [--name NAME ...]` (`grovylib/tls.py`, using the `openssl` command; default name: this machine's full
host name) makes, each time, two certificates for exactly those names and IP addresses, valid 800 days (iOS refuses
more than 825; `grovy doctor` warns 30 days before):
* `grovy.crt`, what devices install: a CA, because phones only offer to trust a CA (`serverAuth` only). Its key
  signs the next certificate and is then deleted (it only ever existed in a 0700 temporary folder, which a later run
  removes if a killed run left it): it can never vouch for anything else. That is the protection. Its **name
  constraints**, pinned to those names and addresses, are a second guard only where enforced: Android ignores them
  on an installed certificate (and they aren't marked critical, so a client that doesn't understand them accepts
  it). `grovy doctor` checks that the served certificate is signed by `grovy.crt` (an interrupted run could leave
  them mismatched).
* `server.pem`, what the daemon serves (certificate and key in one file, 0600): an ordinary server certificate
  (`CA:FALSE`), signed by the above. Firefox refuses a server certificate that is a CA itself, so it can't be one file.

X.509 can't exclude subdomains, so a name also covers its subdomains; a name must therefore have a dot (`dev` would
be a whole top-level domain), except `localhost`. Every run makes a new pair, which each device installs again (with
no lasting CA, nothing else could stay the same). A name other than the machine's own also needs `GROVY_HOSTS`;
`grovy tls init` says so.

**Getting the certificate onto a device.** `grovy tls init` also writes the certificate alone (no key) to
`$STATE/tls/grovy.crt` and prints how to install it (Firefox, Linux system-wide with `trust anchor`, iPhone,
Android), with its SHA-256 fingerprint. You copy that file over yourself (cable, AirDrop, USB stick): grovy **never serves it**. Over
plain HTTP anyone on the path could swap it, and with it any fingerprint shown beside it; over HTTPS it's useless
(a device that can open the page already trusts it). The fingerprint to check is the one the computer prints, against
the one the device shows for what it installed.

**Plain HTTP to the HTTPS port.** The daemon looks at the first byte of each connection, in the connection's thread
(the TLS handshake also runs there, never in the accept loop), under one deadline (`HEADER_DEADLINE`) for handshake
and headers together, and under idle eviction. A TLS handshake gets TLS; anything else gets `HTTPS_PAGE` for every
request: it links to `https://<same Host>/` (with `?token=` only if the request carried the right one, so an old login
link still works in one tap; the Host check requires a numeric port and no IPv6 zone id, since the Host is echoed)
and, with grovy's own certificate, says to install `grovy.crt` first. It never sets a cookie or shows anything
private. TLS reads that fail (a preconnect closed unused, a connection the deadline cut) end the connection quietly.

## Setup and cleanup

`grovy setup` (`grovylib/setupflow.py`, drawn with `grovylib/tui.py`) asks every question first, then shows one
review listing only what has to change, and applies it on a yes, step by step (✓/✗; the first failure stops it and
points to `grovy cleanup`). The questions: role (trunk, the default, or graft: joining a trunk, see "Other
machines"), the address (a menu of this machine's addresses: this computer only (the default, with a warning that
other devices can't open it), VPN (100.64/10), local network, public, everywhere), the port (the recorded one or
`GROVY_PORT`/7333; one that something else listens on is refused once and suggested a free one; typing it again uses
it, for that run only), HTTPS (only asked when other devices can reach it; default no; no writes `GROVY_TLS=off` into
the unit so an old certificate isn't served). The changes: the `~/.local/bin/grovy` link, bash tab completion (`completion.SCRIPT` in bash-completion's
per-user folder, loaded on the first tab; only written over if it is grovy's own, by its first line), the token and the
`custom.*` templates, a certificate (`tls.init`, for the address, or every address for 0.0.0.0, and the host name,
unless the current one already covers them), the systemd user service (previous version kept as `.bak`), starting
it, linger. Each change is recorded in `$STATE/setup.json` (role, address, port, https, the link it made, services it
wrote, `linger: true` if it turned linger on; that flag survives reruns). On a computer already set up, it first
offers: change settings (the recorded answers preselected), show the login link, or remove (= `grovy cleanup`).
It ends with the login link: a QR code and the link when other devices can reach grovy, else the link and an offer
to open it in the browser (only when asked in person); if the daemon answering still runs other settings (one
outside the service), it says so instead. A failing `enable-linger` is a warning (grovy then starts at login), not
a failure. Answers are preselected from the record, or for an install older than it from the unit itself
(`GROVY_BIND`, `GROVY_PORT`, `GROVY_TLS`; HTTPS on when `server.pem` exists and isn't turned off); a recorded address
that isn't up right now stays offered and the default. With `-y`, every question takes its default (`tui.AUTO`)
and it applies; without a terminal and without `-y` it shows the plan, changes nothing and exits 2. An address that
isn't up right now can't be probed for its port: that port counts as free. HTTPS with no address or
host name to put in the certificate is refused. The unit carries `GROVY_HOME`/`GROVY_STATE_DIR` when they are set,
and `PATH` quoted. Ctrl-C stops it with a line saying what stays; flags
(`--role`, `--bind`, `--port`, `--https/--no-https`, `--no-service`, `--dry-run`) answer questions up front.

`grovy cleanup` (`grovylib/cleanup.py`) plans first, shows the list, and applies it on a yes (`-y` without asking,
`--dry-run` only shows; looking makes no folder: one created by the look itself is removed). It refuses to start when
a `grovy`/`grovy-tunnel` unit runs another grovy folder (its `ExecStart`, `%h` expanded): that grovy shares the
state. Steps that stop something (a service, a daemon) stop cleanup if they fail; steps that remove what a rerun
needs (the state with its record, the tunnel key) run last and are skipped once anything failed, so `grovy cleanup`
again retries exactly what's left. A hand-started daemon's pid is checked again just before it is stopped (a daemon
that doesn't answer is a failure, not "gone"). It stops and removes the `grovy` and `grovy-tunnel` services and unit files (and `.bak`),
stops a daemon running outside the service (by the `pid` the daemon reports in `status`; a daemon too old to report
one makes cleanup stop before changing anything), removes the link only if it points to this grovy folder (the completion file only if it is grovy's), turns
linger off only if the record says setup turned it on, and removes the state folder, the ccs symlink and the
attachments folder. The grovy home is kept unless asked (`--remove-home`), and running sessions are ended only on a yes
(`--end-sessions`); they keep running in plain tmux otherwise (until the user manager exits at the last logout, once the
service and linger are gone; their hooks recreate an empty state folder). Without a record (installs older than it), it removes
what it finds in those places. A folder is only ever deleted when it is named for grovy (or ccs), is not the home
folder, `/` or one of the home's parents, and doesn't hold the grovy code: a mistyped `GROVY_STATE_DIR=~` can't
wipe a home. It refuses to run inside a grovy session, which it would cut off. The grovy folder is never touched.

**`grovy update`** (`grovylib/update.py`) updates the grovy folder from its upstream branch: it refuses without one,
with uncommitted changes to tracked files, and when the branch has commits of its own (it only fast-forwards: no
merge, no rebase), fetches, lists the incoming commits (cleaned of control characters) and asks (`-y`; without a
terminal and without `-y` it changes nothing and exits 2; `--check` only shows). After `git merge --ff-only` it
checks that `grovy`, `grovylib.hook` and `grovyd` import in a fresh interpreter; if not, `git reset --keep` back to
the commit it came from, and nothing is restarted. Then it restarts what runs the code: the `grovy` service, else a
daemon started by hand in a tmux pane (the pane whose process is the daemon's pid, respawned with its own start
command), and the `grovy-tunnel` service; then waits for the daemon to answer. Claude sessions are never touched;
those started before keep their `--settings` until ⋯ → Update session. `--no-restart` updates the code only.

**Update check** (`grovylib/update.py`, `extensions/update.js`). Separate from `grovy update` (which fast-forwards the
git upstream), this is a passive "is there a newer *release*?" check against GitHub's tagged versions. The daemon's
reconcile loop calls `check_for_update()`, which asks `https://api.github.com/repos/<repo>/tags` at most once a day
(generic `User-Agent: grovy`, nothing about the user sent), picks the newest semver tag, and caches it in
`$STATE/update.json`; a network error is kept there with the last good tag so a flaky connection never clears what was
known. The current version is `git describe --tags` of the grovy folder (so a non-tagged or non-git checkout compares
nothing). `GET /api/update` returns the cached comparison (never touches the network); `POST /api/update` is the
Settings sheet's **Check now** (forces a fetch). The phone shows it under ⚙ Settings as "Update available" (a newer tag
exists) or "Check for updates". Opt out entirely with `GROVY_UPDATE_CHECK=off` (no request is ever made, and the
Settings entry disappears); point it at a fork's tags with `GROVY_UPDATE_REPO=owner/repo`.

## Configuration (environment variables)

| var | default | |
|---|---|---|
| `GROVY_BIND`, `GROVY_PORT` | `127.0.0.1`, `7333` | HTTP listener (`grovy serve --bind/--port` too) |
| `GROVY_TOKEN` | `$STATE/token` | web UI token (auto-generated) |
| `GROVY_HOSTS` | unset | extra accepted `Host` names, comma-separated |
| `GROVY_TLS_CERT`, `GROVY_TLS_KEY` | unset | serve HTTPS with this certificate (else `$STATE/tls/server.pem` if `grovy tls init` made one; see "HTTPS") |
| `GROVY_TLS` | on | `off` = plain HTTP even if there is a certificate |
| `GROVY_AUTH` | `on` | `off` = don't require the token (enrollment only) |
| `GROVY_STATE_DIR` | `$XDG_STATE_HOME/grovy` → `~/.local/state/grovy` | all state, mode 0700 |
| `GROVY_TERMINAL` | `off` | `on` = another machine (this one's trunk) may open a terminal on this machine's sessions (`grovy attach pc:NAME`, see "Other machines") |
| `GROVY_HOME` | `$XDG_CONFIG_HOME/grovy` → `~/.config/grovy` | your own files: `custom.css`/`custom.js`, `themes/`, `instructions.md`, `plugins/`, `peers.json` (`GROVY_CONFIG_DIR` is the older name; `GROVY_HOME` wins). Passed on to sessions started from it |
| `GROVY_PERMISSION_TIMEOUT` | `600` | seconds a permission waits for the phone (fixed per session at `grovy new`) |
| `GROVY_PERMISSION_TIMEOUT_FALLBACK` | `park` | what a timed-out request does: `park` auto-declines (turn ends, session goes idle, phone stays in control); `terminal` hands it to Claude's terminal dialog (for users at a terminal) |
| `GROVY_CLAUDE` | `claude` | claude executable |
| `GROVY_PROJECTS_DIR` | `~/dev` | where ＋ → New project makes projects |
| `GROVY_NOTIFY_CMD` | unset | command run with a short message on stdin (see below) |
| `GROVY_PUBLIC_URL` | unset | appended to notifications as a link |
| `GROVY_DEBUG` | unset | log HTTP requests |
| `GROVY_WIDGETS` | `1` | `0` = no grovy hint at SessionStart (widgets, `grovy help`); `instructions.md` still goes (applies to sessions started afterwards) |
| `GROVY_OOM_AVOID` | `1` | `0` = don't move sessions out of systemd-oomd's way (see "Out of memory") |
| `GROVY_PLUGINS` | `1` | `0` = load no plugins: neither `~/.config/grovy/plugins/` nor the built-in ones (see "Making it yours") |
| `GROVY_SUBAGENT_HOOKS` | `0` | `1` = forward every hook of subagents (normally only permission requests, notifications, start/stop and tool calls, which feed the background list) |
| `GROVY_UPDATE_CHECK` | `on` | `off` = never ask GitHub whether grovy is up to date (see "Update check") |
| `GROVY_UPDATE_REPO` | `Garfield1002/grovy` | `owner/repo` whose tags the update check compares against |

## Notifications (Telegram or anything else)

`GROVY_NOTIFY_CMD` runs, without a shell, for: *permission needed*, *needs input in terminal*,
*turn finished*, and *error*. Each message is one line, `[name] reason` (+ link), and never contains
command output or the full prompt. It is rate-limited to one per session per kind per 60s, and runs
in a background thread with a 15s timeout, so a failing bot never blocks hooks or Claude.
`examples/notify-telegram.sh` posts to an existing bot (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).

**Push notifications on your devices (Web Push).** Needs HTTPS (see "HTTPS"): browsers allow service workers and
push only on a secure page. ⚙ → Notifications (on the session list; `extensions/push.js`) turns them on per device: it asks for permission
right inside the tap (iPhone shows the prompt nowhere else), subscribes with grovy's VAPID key and registers the
subscription's endpoint with the built-in plugin `plugins/push.py`, which sends a test. On iPhone it only works in
grovy opened from the home screen. The plugin listens to the same moments as `GROVY_NOTIFY_CMD` (its `notify` event,
not rate-limited) and sends each subscribed
device an **empty** push through its browser's push service (Apple, Google, Mozilla: the only way to wake a phone),
which so learns that something happened and when, never what. The service worker (`sw.js`) then fetches the text
from grovy (`POST /api/x/push/pending`, with the login cookie, over HTTPS) and shows it; tapping it opens the session.
Hence no payload encryption, and no crypto code in grovy: the VAPID key (P-256, in the plugin's `data_dir()`, 0600) is
made and used with the `openssl` command (ES256 tokens, one per push service, reused for 11h).
* All of grovy is **one notification, a stack**: a line per session (its latest news, newest first, at most 6), kept in
  the notification's own `data`, so dismissing or tapping it starts a new stack. It alerts when it appears, and again
  only for news that needs you (input, error); a finished turn updates it silently. Tapping it opens the session if
  it holds one, else the list. The badge (`assets/badge-96.png`) is white on transparent: Android draws it as a mask.
* Every push shows a notification (browsers count silent ones against the site, and Safari drops the subscription):
  one that finds no new message (an earlier one took it) redraws the stack quietly; one that can't reach grovy says
  "open grovy to see". While a grovy window is in front, news is shown and closed at once (the page shows it). Pushes carry a `Topic` per session and kind, so a phone that was off gets one of each, not a burst.
* On iPhone, `subscribe()` must run inside the tap itself: the extension fetches the key and the service worker
  beforehand, and calls it first thing (it asks for permission itself). It never unsubscribes a device on its own.
* Messages wait per device (at most 20, in memory: lost on a daemon restart) until its service worker takes them.
* A push service answering 404/410 ends that subscription. A device re-registers its subscription on each start.
* `GROVY_PUSH_CONTACT` (default: grovy's GitHub page) is the contact put in the tokens; Apple refuses placeholder
  addresses. Redirects from a push service are not followed (they would carry the token elsewhere).
* Untested against real push services from here: Apple's in particular (a home-screen app on an iPhone).
* The service worker caches nothing and handles no page requests, so the app is never a stale copy; the page
  registers it on every start, so an update reaches devices. `/sw.js` is public (nothing private in it).

## Making it yours

grovy's page can be extended by scripts that use one documented object, `window.grovy`, the same way for grovy's own
built-in extensions and for the user's. Everything personal lives in `~/.config/grovy/`, the *grovy home* (`GROVY_HOME`, formerly `GROVY_CONFIG_DIR`, still accepted), outside
the repo, so updates never conflict with it. `grovy setup` installs commented templates of `custom.css` and `custom.js`.

* **Built-in extensions** are `extensions/*.js` in the grovy folder, loaded in file-name order right after grovy's own
  script. They are ordinary features written against `window.grovy` only: `context-bar.js` (the line above the message
  box, see "Status info"), `git.js` (see "Git"), `doc.js` (see "Document notes"), `overleaf.js` (see "Overleaf"), `github.js` (see "GitHub"), `issues.js` (see "Issues"), `links.js` (http(s) links in replies get an icon and a tint; a bare address shows as
  its host and its path (faint), the middle of a long one cut, set like code and like git.js's links, the full address as the title; inline code that is
  exactly an address becomes a link, `target=_blank` and `rel=noopener noreferrer` like markdown's; the address is read
  with `URL()` and only http(s) is touched), `math.js` (see "Math"), `voice.js` (see "Voice mode"), `swatch.js` (a dot of the colour in front of inline code that is exactly a hex colour,
  `#rgb`/`#rgba`/`#rrggbb`/`#rrggbbaa`: the only thing put in its `style`, after that check; code blocks are left
  alone), `widgets.js` (the widget types, see "Widgets") and `help.js` (⚙ → Help: short reading-pane guides to grovy's
  features drawn from markdown with `grovy.md`, one entry per topic, starting with the issue loop). Each registers with `grovy.extension(name, setup, {about})`; the setups run at start-up,
  after `custom.js`, so `grovy.disable(name)` there turns one off (or replace it: disable it and copy it under another
  name).
* **⚙ → Extensions** (the home screen's cog, `index.html`) lists every named extension with its `about` line and a switch. A switch
  saves at once through `POST /api/extensions {name, on}` into `extensions-off.json` in the state dir (one list for
  every device; names must match `[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`, at most 200, and anything else in the file is
  ignored). `load_index()` puts the list in a `<meta name="grovy-off">` tag, and the page skips those extensions at
  start-up like `grovy.disable()`. The file is part of the page's reload check, so the next page load gets the change.
  It applies on reload only ("Reload to apply" shows while the switches differ from what's running), since an
  extension can't be undone live. One turned off in `custom.js` shows as such and can't be switched on here. Turning
  off an extension whose daemon plugin stays on (git, push) only hides its page side.
* **Themes** (⚙ → Theme, home menu) are CSS files: built-in ones in `themes/` in the grovy folder (`nature.css`), the
  user's in `~/.config/grovy/themes/NAME.css` (NAME `[a-z0-9][a-z0-9_-]{0,31}`; one with a built-in's name replaces
  it, unless it can't be used, e.g. a dangling link or a refused file: then the built-in shows; an empty file is used,
  so it blanks the built-in). `POST /api/theme {theme}` (a listed name, or `null` for the default look) saves the choice to `theme.json` in
  the state dir (under a lock: the temp file of `atomic_write_json` is per process), for every device; the page then reloads. `load_index()` adds the chosen theme as
  `<style id="theme-css">` right after the built-in styles (so before extension styles and `custom.css`, which keep
  the last word), read with the same rules as `custom.css`, and lists the themes and the choice in a
  `<meta name="grovy-theme">` tag. A choice whose file is gone or refused means the default look. The default look
  has a few tokens only themes need: `--title-font` (titles, session names, reply headings, widget titles, section
  labels), `--grain` (an image under the page and its bars), `--tree` and `--tree-opacity` (the backdrop). Themes
  may restyle anything else too, but only the tokens are a stable API. The logo, the icons and the working dot keep
  their shapes: they only take the theme's colours (the logo is a mask filled with `--fg`, the dot is `--busy`).
* **`custom.css`** is added after the built-in styles (a later rule with the same selector wins).
* **`custom.js`** is added after the built-in extensions, as its own inline `<script>`. It is documented in
  `examples/custom.js`. `window.grovy` is a frozen object defined in the "extensions" part of `index.html`:
  * DOM and API helpers: `h`, `md`, `api`, `ask`, `say`, `sheet`, `css(text)` (placed before `custom.css`, which
    keeps the last word).
  * `slot("composer")`: the place above the message box (below the reply buttons), where the context bar sits.
  * `slot("header")`: the top bar, beside the session's status pill (hidden on the home screen), where the GitHub
    extension puts a review session's PR button and Git its HEAD-vs-`origin/HEAD` chip (wide screens only). It takes no room when every element in it has `hidden` (a `:has`
    rule; elements hidden another way, or bare text, count as shown).
  * The open session: `session`, and `state` as a copy.
  * `draft(text)`, and `send(text)`: the Send button's request, never forced, through the send hooks.
  * `widget(type, render)`: adds or replaces a widget renderer.
  * `math(render)`: draws the math in replies (`render(tex, display)` returns a node or throws); replaces the built-in.
  * `menu(label, run, {where, when, section})`: a menu item; `where` is "session" (default, the open session's ⋯ menu),
    "home" (grovy's ⚙ Settings sheet), "new" (the ＋ button) or "both". `when(state)` (the open session's state, null at
    home) shows it only when it returns true (a throwing or non-true `when` hides it). `section` groups it under a header
    in the session menu ("Conversation", "Session", or a name of its own, in that order then first-seen). Every item also
    appears in the command palette (Ctrl/⌘+K).
  * `call(name, args)`: a command (grovyd's), as you. `define(name, run, {doc, label, args})`: a page command (in the
    palette; from an extension named after it). `interactive(name, fn)`: replaces the palette's generated form for a
    command. See "Commands" → "The page layer".
  * `key(combo, run, {label})`: a shortcut; `label` names it in *Settings → Keyboard shortcuts* (else it's listed as
    *Added by an extension*). `run` may be a command's name instead of a function: the palette runs it (its form, if
    it needs one).
    * It needs Ctrl or Alt (F-keys excepted), so it can't take typing.
    * Grovy's own Ctrl+Enter and Alt+↑/↓ are refused, and so are the browser's F5 and F12. Ctrl+K (the command palette)
      is *not* refused: a `grovy.key("Ctrl+K")` is matched before the palette and overrides it.
    * With Alt alone (Option on a Mac turns letters into symbols), letters and digits also match by physical key.
    * That fallback doesn't apply with AltGr (Ctrl+Alt), which types characters such as `@` that must stay typeable.
    * Shift is refused with a symbol: name the symbol it types instead.
  * `tip(node, label, {combo})`: a button's hover `title` and `aria-label`; with `combo` (written as for `key`, but a
    reserved or bare one is allowed since nothing is bound) the title also shows the key — `Send (Ctrl+Enter)` — and only
    with a keyboard. Returns the node. `normCombo(c, {display:true})` skips the binding rules for this. Internal buttons
    don't call it: the static ones get a title from the start-up loop, and Send renders its own from `comboLabel`.
  * `on(event, fn)`:
    * `render`: a message node was built and may be changed (the event is a copy).
    * `update`: a copy of the open session's state, and a detail object: `lastEventId` (the newest event's id), and
      `events` (its recent hook events, as the page has them) and `permissions` (the requests waiting on the user),
      copied each time they are read, so a hook that doesn't need them costs nothing.
    * `route`.
    * `send`: may rewrite the text, or return `false` (or blank text) to keep it from being sent. It runs before the
      check that attachments don't go with a `/` or `!` command. An `async` hook stops the
      send, since its answer would come too late.
  * `extension`, `disable`, `extensions`.

  Start-up waits for `DOMContentLoaded`, so everything the extensions register is there for the first paint. A callback
  that throws, and an error while an extension loads, shows an error at the top of the page that stays until tapped.
  The failing callback is skipped. A `send` callback that throws stops that send.
* **`instructions.md`** (up to 16 KB) is appended to what the SessionStart hook tells Claude, after grovy's hint
  and even with `GROVY_WIDGETS=0`: for example how to use a widget type `custom.js` adds. It is read at each start,
  resume, `/clear` and `/compact`.
* **`plugins/*.py`** run inside the daemon, loaded once it is serving (restart it to reload; `GROVY_PLUGINS=0` loads
  none, built-in ones included; events in the first moments after a start may not reach them). grovy's own built-in
  plugins (`plugins/*.py` in the grovy folder, such as `git.py`, see "Git") load first, the same way and with the same
  `Api`. A user plugin with the same file name (or the same module name: `a-b.py` for `a_b.py`) replaces the
  built-in one. Until plugins have loaded, `/api/x/...` answers 503 "still loading" (404 only with `GROVY_PLUGINS=0`),
  so a page asking just after a restart can tell "not yet" from "no such plugin". If loading itself fails (not one
  plugin: the loader), it's logged and the routes answer 404, never "still loading" for good. Each defines `setup(grovy)` and uses the `Api`
  it is given (`grovylib/plugins.py`, example in `examples/plugin.py`):
  * `on("event" | "state" | "notify", fn)`.
  * `route("GET" | "POST", path, fn)` for `/api/x/PLUGIN/PATH`. It sits behind the token. POST is checked like the
    rest of the API. A GET also needs an `X-Grovy: 1` header, which `grovy.api` sends and a tapped link or a page's
    navigation can't. Keep GET routes read-only all the same.
  * `command(fn)` (one per plugin): answers `grovy x PLUGIN ...` run inside a session, so a plugin can give the
    session's Claude a verb. `fn(cmd)` gets `cmd.args`, `cmd.session` and `cmd.cwd` (for a relative path) and returns
    the text to print, or `(status, text)`. The CLI forwards it over the daemon's socket; the file-sharing plugin
    (see "File sharing") uses it. A verb that does what one of the plugin's commands does calls
    `cmd.check(NAME, args)` first (`registry.gate` as the session, or `local`: by name only without args; an ask
    refuses, `grovy x` can't wait), so it is never a way around the grants: `grovy x share` is checked as `share.new`
    (with its path), `grovy x doc note` as `doc.comment.new`. `grovy x github` isn't (it only edits the calling review
    session's own draft, which `github.draft.set` leaves to you).
  * `download(path, name=None, session=None)`: offer a file on disk to the phone, returning a `/xfile/TOKEN` URL. The
    file is **not** copied; grovyd serves it straight from `path` (absolute) as a download (see "File sharing"). The
    offers live in a bounded in-memory registry on the plugins host, so they are lost on a restart.
  * `sessions()` and `session(name)`, as copies.
  * `send(session, text)`: the phone's rules, never forced, with a copy as its result.
  * `projects()`, `start_issue(folder, text, start=, name=, note=)`, `close_issue(name, idle_only=True)`, `issues()`:
    issues owned by the plugin (see "Issues"): started from a given commit, with the plugin's own SessionStart note
    instead of the issue one, tagged with the plugin's name (`issue.tag`), so Finish issue and rebase refuse them and
    only that plugin can close them; `close_issue` refuses, by default, while Claude is mid-turn or waiting on the
    user. The GitHub plugin's review sessions are made this way.
  * `define(name, fn, ...)`, `type(name, ...)`, `call(name, args, caller=)`, `cell()`, `stream()`, `invalidate()`:
    commands and domain types of the plugin's own, and grovy's objects (see "Commands" → "Plugin commands").
  * `log()`.

  Isolation:
  * Store only queues the callbacks, with copied arguments, while it holds its lock. One worker thread runs them, so a
    slow or failing plugin never delays hooks, permissions or the page. Past 1000 waiting calls, new ones are dropped
    and logged.
  * Each `setup` runs on its own thread with a 10s deadline. A plugin that fails to import, raises (`SystemExit`
    included) or overruns is skipped whole: nothing it registered stays, and `on`/`route` refuse calls once `setup` is
    over (`define` and `type` too). Two files that map to the same module name (`a-b.py`, `a_b.py`): the second is
    skipped.
  * A route runs on its own thread with a 30s deadline (504). At most 8 run at once (2 of them kept for the phone, 3 at
    most for any other caller: see "Plugin commands"), hung ones included (503), so they
    can't use up the server's connections. An answer must be JSON (no NaN), at most 4 MB, with a status that can carry
    a body. A `command` runs the same way, sharing those 8 slots and the deadline; its answer is text (≤ 4 MB), and a
    non-zero status prints it on stderr with that exit code.
  * A plugin that failed can't use its `Api` any more, even from a thread it left running.
  * A callback or route that raises is logged (a route answers 500), and the rest carries on.

The daemon rereads `extensions/`, `custom.css`, `custom.js`, the theme folders and `theme.json` when they change (mtime, size or inode: a save replaces the file; next page reload, no restart). Each
script's CSP hash is computed from exactly the block grovyd inserts, so nothing is loosened: only that text runs.
grovyd skips a file, with a line in the log, when it:
* is not a regular file;
* is over 256 KB;
* is not UTF-8, or contains a NUL;
* contains what would end its block early: `</style` in CSS; `</script` or `<!--` in a script.

Line endings are made LF, because the browser hashes a script after doing the same.

`custom.js` runs with the page's full access: it can read the conversation and use the API with your login. Plugins
likewise run with the daemon's rights. That is no new power: whoever can write your config folder can already change
grovy itself. It does make the config folder worth watching. A prompt-injected Claude that writes there gets
persistence: a `custom.js` that approves requests, or an `instructions.md` read by every new session. Claude's own
permission settings decide whether it may write outside the project. Check what changed there if a session did
something you didn't expect, and never install a `custom.js` or plugin you don't understand.

## How it works

**Identity.** Three different IDs, kept apart:
* *grovy name* (`api`): stable; validated `[A-Za-z0-9][A-Za-z0-9_-]{0,31}`.
* *tmux session* `grovy-api`: tagged with the tmux option `@grovy=api` and always addressed exactly
  (`=grovy-api`). A session counts as managed only if it carries the tag, and tmux is the authority on whether it exists.
* *Claude session_id*: learned from `SessionStart`. It changes on `/clear`, `/resume`, etc., and the latest one is
  stored in the registry for `grovy resume`.

  The hook command line is `grovy hook api`, so events are attributed from argv, not from cwd.

  **Subagents** run under the same settings, so their hooks call `grovy hook api` too, with the parent's
  `session_id` plus `agent_id`/`agent_type` (verified, Claude Code 2.1.325). The adapter forwards only
  `PermissionRequest` and `Notification` (they wait on you), `SubagentStart`/`SubagentStop`, and the subagent's
  `PostToolUse` (sent without waiting, never steered, its `tool_response` cut to `backgroundTaskId`). The daemon
  routes those last three to the background list only (see *Background work*), never to the session's state: a
  background subagent's `PostToolUse` can arrive after the parent's `Stop`, which would show an idle session as
  working. Nothing is printed for `SubagentStart`, so subagents never get grovy's guide (a forked subagent inherits
  its parent's context, guide included). `GROVY_SUBAGENT_HOOKS=1` forwards everything.
  Several sessions can share a project. A `claude` started inside a session (e.g. by a tool) does not
  inherit `--settings`, so it can't pose as the session.

**State** (per session, from hooks, never from screen scraping):

| event | state |
|---|---|
| tmux session created | `starting` |
| `SessionStart` | `idle` (ready for input) |
| `UserPromptSubmit`, `PostToolUse` | `working` |
| `PermissionRequest` | `needs_input` (with a pending request) |
| `Notification` `permission_prompt`/elicitation without our pending request | `needs_input` (terminal-only dialog) |
| `Stop` | `idle`, even with background work running (Claude accepts input meanwhile); the work is listed separately |
| `StopFailure` | `error` (input allowed) |
| `SessionEnd` or tmux session gone | `exited` |
| anything we can't vouch for | `unknown` |

`Notification idle_prompt` also re-asserts `idle`. A 10s reconciliation loop runs a single
`tmux list-panes` to detect vanished sessions. It never infers idleness from silence.

**Permissions.** `PermissionRequest` runs the hook synchronously. The hook connects to the daemon
socket and blocks while the phone shows the tool name and full input (Bash commands verbatim).
*Allow once* or *Deny* goes back as documented hook JSON
(`hookSpecificOutput.decision.behavior`). Verified with Claude Code 2.1.325:

* **The terminal dialog is shown while the hook waits.** Answering in the terminal makes Claude
  kill the hook. The daemon sees the socket close and marks the request `expired`, so the phone can't
  answer a dialog that no longer exists.
* The first decision wins; later or concurrent ones get HTTP 409. The UI only reports `delivered`
  after the hook has actually written the decision.
* If the daemon is down or crashes, the hook exits 0 **with no output**, and Claude's normal terminal dialog
  takes over. **Nothing is ever approved by default.**
* **Timeout (`GROVY_PERMISSION_TIMEOUT`): `park` by default, so an unanswered request never leaves the chat
  blocked.** grovy auto-declines with a message telling Claude the user is away on their phone, to not take
  irreversible actions and to wind down — so Claude's turn can end and the session return to `idle`, where the
  phone is in control, rather than blocking on a terminal dialog. (The decline only *asks* Claude to stop; it
  may instead try another path and raise a fresh request — which parks the same way, so each step is a safe
  deny, never a block.) The request stays in the transcript (shown as "no answer in time — declined/skipped"),
  so the user reads it later and replies with an ordinary message. This matters because a grovy user often has
  **no terminal to fall back to**, and a chat blocked overnight on a dialog nobody can reach is the worst case.
  A decline never approves anything, so the invariant holds. `GROVY_PERMISSION_TIMEOUT_FALLBACK=terminal`
  restores the old behaviour (no opinion → Claude's terminal dialog) for users who do sit at a terminal. The
  "hook went away" case (answered in the terminal, or Claude moved on) is always no-opinion, never parked.
* No "always allow" and no rule changes. Your permission rules, deny rules and mode still apply first, so the
  web page only ever sees what Claude would have asked you anyway. In auto mode that's much less.

**Questions.** Claude's `AskUserQuestion` also arrives as a `PermissionRequest`, with the full
structured questions. The phone shows a question card: option buttons, multi-select toggles, and a
"type your own" field. Tapping only selects; nothing is sent until **Send answer**. The answer goes back as
`decision.behavior = "allow"` with `updatedInput.answers = {question: answer}`, and **Skip** sends a deny telling
Claude to use its judgment. Verified with real Claude 2.1.325, in auto and default mode, including free-text answers.
The terminal picker stays live in parallel, and whichever is answered first wins. A question that times out is
parked like any other request (above): it's auto-skipped rather than left blocking.

**Prompts.** Claude Code has no input API, so grovy types into the pane. Prompts up to 20,000 characters
are **typed** in 64-character `send-keys -l` chunks with 15ms pauses, with `C-j` for newlines and every `;` sent as a
raw byte (tmux drops a trailing `;` from an argument). Small bursts aren't detected as a paste, so Claude receives the
text as the user's own words. A real paste gets wrapped as `<pasted_content>`, which Claude treats as quoted material.
Longer prompts take the literal bracketed-paste path, with control characters stripped:
`tmux load-buffer -` (stdin, no shell) → `paste-buffer -p`. Then `send-keys Enter`. Safety rules:

* Permission cards show the complete tool input: special renderings (commands, diffs) plus every remaining field
  under "other fields". If the input is too large to show completely (over 512 KB), **Allow is disabled** on the
  phone and you approve or deny it in the terminal.
* Prompts are typed only when hook-derived state is `idle`/`error`, no permission is pending, the pane still
  belongs to that session (re-checked just before pasting), and no other web prompt is in flight.
  Otherwise they **queue**, survive daemon restarts (`prompts.json`), and are typed on the next `Stop`.
  While typing, each chunk and the final Enter re-check `_still_safe`: a per-delivery `injecting` token (the
  prompt's id, set when typing starts and cleared by **any** state change — a new turn, a restart, even a
  mid-turn compaction) must still be ours, or typing aborts with Enter unsent.
* Lifecycle: `queued` → `injected` (typed) → `submitted` (only when a matching `UserPromptSubmit` hook arrives).
  With no confirmation within 30s the prompt becomes `unconfirmed`. `/clear` and `/compact` emit no
  `UserPromptSubmit`; their receipt is `SessionStart` once they finish, so they get 10 minutes (compaction can
  take over a minute). **Prompts are never retyped
  automatically**, and `injected` is persisted *before* typing, so a crash can't cause a double send.
* Dropped Enter: Claude Code (2.1.337) ignores Enter for several seconds after its `SessionStart` hook while it
  finishes starting up, and leaves the text in its input box; a new issue's first message sat there unsent. Until
  `UserPromptSubmit` confirms a typed (non-command) prompt, `_watch_submit` looks at the pane every 2s for 24s and,
  only if the input box (the last `❯` line) still starts with that prompt's text and `_still_safe` holds, presses
  Enter again (`tmuxctl.resubmit`). A taken prompt clears the box at once and a dialog draws its own `❯ 1. Yes`
  line, so it can't send twice or answer a dialog. The status line is no readiness signal: it first runs before
  Enter works.
* Receipts, WhatsApp-style: ✓ `queued` (grovy has it); ✓✓ `injected` with `typed` set (Enter was pressed, so Delivered bubbles float the time and ticks right, on the last line when it fits (`.st.in`).
* Full-screen message box: the box grows to 40% of the window, then takes the whole screen by itself while you type (not on opening a session with a long draft: the conversation shows first) (`#composer.full`, a fixed overlay; with `interactive-widget=resizes-content` the keyboard shrinks it rather than covering it). A ⤢ button in the box's top corner, shown from about three lines, toggles it by hand; shrinking a draft back keeps it small until the box is emptied. It returns to the small box when the message is sent or cleared, on switching session, and on Esc (after closing the `/` picker). While it's open the text runs edge to edge with no frame, a small "Message to NAME" title shares the top line with ⤡ and ✕ and send floats at the bottom right (the text gets bottom padding so its end can scroll clear of it); the reply chips, background-work line, hint, quote button and `composer` slot (the context bar) are hidden; the attachments and `/` picker stay. It pushes a history entry (`{full: 1}`, like the page viewer's), so the phone's back button shrinks it (and, like ⤡, keeps it small until the box empties); leaving full screen any other way pops that entry. It also shrinks when the session exits (its buttons are hidden then), sets `inert` on the header, sidebar and conversation while open, and on iOS (which ignores `interactive-widget`) follows `visualViewport` so the keyboard doesn't cover Send. The hint stays, cut to one line; attachments take at most a quarter of the height.
* Markdown as you type: the message box (`richBox` in `index.html`) is a `contenteditable` (`plaintext-only` where the browser has it) that shows markdown the WhatsApp way, the markers kept and dimmed: bold, italic, strikethrough, `code`, code blocks, `> ` quotes, headings and list markers (`richSegs`, pure, its pieces always join back to the exact text, so a caret offset is the same before and after a re-render). It answers like the textarea it replaced (`value`, `placeholder`, `setSelectionRange`, `selectionStart/End`, `focus`, `input` events), so the composer code didn't change. It re-renders only when the styling must change (compared by signature: plain typing leaves the browser's DOM alone), never while a phone keyboard composes a word (`isComposing`; again at `compositionend`), and puts the caret back by text offset. Enter, paste (plain text only) and undo/redo are its own (`beforeinput`): a browser would insert divs or rich HTML, and its undo stack points at nodes a re-render replaced. Typing within a second is one undo step; text set by the page (a session's draft, a quote, cleared after sending) starts undo afresh, so it never brings back another session's draft. Ctrl+B and other format commands are refused: markdown is typed. A `<br>` ending the box or a browser-added line is padding, not a newline; a browser-added `<div>`/`<p>` line, even an empty one, starts a line of its own after anything before it. Undo puts the caret where that change began (the end of what the old and new text share), and the page setting the text, undo, or a blur also ends a composition that never sent `compositionend`. A pasted `text/uri-list` drops its `#` comment lines. At a boundary the caret goes outside a marker (after `**b**` you type plain text). Enter, paste and undo scroll the caret into view. Ctrl/Cmd+Z and Ctrl+Y / Ctrl+Shift+Z are handled on keydown (Chrome only sends undo's `beforeinput` when its own stack, always empty here, has something); a `compositionstart` flag also holds re-renders for keyboards that send `input` mid-word without `isComposing`. The text is read once per change (a `MutationObserver` marks it stale) and caret offsets are found by walking, not cloning: ~10 ms a key on an 18 KB draft on desktop Firefox. Tested in a real browser by `tests/richbox_check.js` (`TestRichBoxBrowser`: headless Firefox, verdict in the top-left pixel).
* The prompt-input component: `richBox` plus its chrome — the 📎 attach button (upload + file chips), the ✕ clear button, and Ctrl/Cmd+Enter to submit — is one factory, `promptBox(opts)` in `index.html`, also exposed as `grovy.promptBox` so extensions get the same box. The message box *is* a `promptBox` (`const box = promptBox({els: …})` adopting the composer's existing `#input`/`#attach`/`#clear`/`#file`/`#atts`, so its CSS and the send/steer/stop button, `/` picker, full-screen and per-session drafts stay composer-only chrome around it); the New issue form (`extensions/issues.js`) builds a fresh one. The component owns the paperclip↔cross swap, the upload (via an `upload(file)` callback the caller points at its endpoint), the chips with their remove ✕, and `outgoingText()` (the typed text plus `Attached: <path>` lines, the one place that composition lives). An upload that finishes after the list is replaced (the composer switching session) is dropped (a generation counter), replacing the old per-upload `view===target` guard. The shared formatting styles moved from `#input` to a `.rtbox` class every `richBox` carries. The `promptBox` checks in `tests/richbox_check.js` cover it in a real browser.
* Scroll to latest: a round ⌄⌄ button above the composer shows when you're more than 300px from the bottom; it gets a dot when a render brought new events while you were scrolled up (auto-scroll only follows when you were already near the bottom).
* Selection: the page is `user-select:none` except message text, code, tool input and widgets, so long-pressing a card or button doesn't start a selection. Selecting conversation text shows a "Quote selection" button docked above the message box; it appends the text as `> ` lines to the draft, and user bubbles render `>` lines as a quote block. The rest of a user bubble is markdown, like a reply (`md(text, {widgets: false})`: a ```` ```widget ```` you type stays code), with its time and ticks floated at the end of the last paragraph. Copy is left to the system's menu. A page can't hide or extend that menu on phones (cancelling `contextmenu` on a touch long-press doesn't stop Chrome on Android showing it, tested), so a floating bar of ours only stacked a second menu next to it. Each Claude reply also has Copy (its markdown) and Quote (its rendered text, first 1000 chars). Quotes start with a `> Claude:` or `> You:` line; the bubble shows that as a label, and tapping the quote scrolls to the loaded message containing its first 60 characters (otherwise it says to load earlier messages).
* Attachments: the paperclip inside the empty text box (files come before the message; once anything is typed it becomes a ✕ that clears the box) uploads each picked file at once (`POST /api/sessions/NAME/attachments`, raw `application/octet-stream` body, which still forces a CORS preflight; name in `X-Filename`; ≤ `MAX_UPLOAD` 100 MB, streamed to disk). Files go to `grovy.attachments_dir()` = `$TMPDIR/grovy-UID[-hash of a non-default state dir]/attachments/SESSION/DATE-TIME-RAND-NAME` (name sanitised, mode 600, `O_EXCL|O_NOFOLLOW`). The `grovy-UID` folder lives in shared `/tmp`, so `private_dir` refuses to write unless it is a real directory owned by us with mode 700 (no planted symlink or open dir). Each upload prunes files older than 7 days. The message names them as `Attached: /path` lines (bubbles render those as chips); `/` and `!` commands can't carry attachments. Sessions get `permissions.additionalDirectories: [attachments_dir()]` in their `--settings` (verified: Read there is allowed without asking, denied in `-p` without it), so sessions started before this need ⋯ → Update session or will ask permission. Uploaded-but-unsent files are kept per session in the browser with the draft. Pictures (png/jpg/gif/webp) show as thumbnails via `GET /api/attachments/SESSION/FILE` (logged-in only; the name must match what `save_attachment` writes; opened `O_NOFOLLOW`, regular files only, under the same `private_dir` check; `Content-Security-Policy: default-src 'none'`, nosniff). Other files, and files already pruned, show as chips.
* Background work (shells started with `run_in_background`, async subagents): `s["tasks"]` mirrors Claude Code's own
  list. Every `Stop` and `SubagentStop` carries the whole list as `background_tasks` (`[{id, type: shell|subagent,
  status, description, command | agent_type}]`, verified 2.1.325) and replaces ours, keeping when we first saw each
  task and what it last did. Between those, a main `PostToolUse` whose `tool_response` has `backgroundTaskId` (a
  shell) or `isAsync`+`agentId` (a subagent) adds it at once, `SubagentStart` adds/refreshes a subagent (unnamed
  internal agents, `agent_type` "", are skipped), a subagent's `PostToolUse` sets its `last` tool and count (never
  re-adding one the list dropped), and a `<task-notification><task-id>X` or `<agent-message from="X">` prompt
  removes X. **A `SubagentStop` doesn't mean the subagent is done**: it also fires when the subagent ends a turn to
  wait on its own background shell, and the same id later fires `SubagentStart` again (verified). Only the list or
  the report ends it. Malformed list entries still count (never hide running work); at most `MAX_TASKS`=50 are
  detailed. The list is cleared by `SessionStart` startup/resume and `SessionEnd`, and not shown once exited. The UI
  shows "idle · ● N running" (pill, session list and sidebar: a separate blue mark, the state dot stays green) and a collapsed strip above the message
  box; tapping it lists each task with how long it has run, its command or agent type, and the subagent's last tool.
  `Stop` events also log `background_names`. Limitation: a background shell started by a *paused* subagent can't be
  attributed to it (the list has no owner field).
* "Worked for …" (in the reply's action row, before Copy and Quote; tap for the list): `UserPromptSubmit` starts `s["turn"]`; each main-agent `PostToolUse` appends `tool_summary` (tool name + its most telling argument, ≤120 chars; first `TURN_TOOLS`=100 kept, all counted); `Stop` records `worked`, `tools`, `tool_count` and ends the turn. In memory only: a daemon restart mid-turn loses that turn's list. Subagents' tools aren't listed there (they show in the background list).
  A turn with steps (below) folds those instead of the tool list.
* **Steps** (`grovylib/steps.py`): what Claude writes between tool calls, and the calls, read live from Claude Code's
  own transcript, since no hook carries them. Claude Code appends one JSONL record per finished content block, so
  steps arrive block by block, never token by token. `UserPromptSubmit` sets `s["tx"] = {path, off, n, more, skip}`:
  the payload's `transcript_path`, read from its current end (from 0 if it doesn't exist yet). If a `tx` for the same
  file already exists, its offset is kept: text typed mid-turn fires `UserPromptSubmit` without ending the turn, and an
  Esc interrupt sends no `Stop`. Readers are the daemon's tailer thread (`STEPS_EVERY`=1s, every session with a `tx`)
  and `ingest`, just before a main-agent `PostToolUse`, `Stop` or `StopFailure`, so the steps written so far come
  before that event. Only complete lines are read; each record of type `assistant` that isn't `isSidechain` gives
  `text` blocks (≤`STEP_TEXT`=4000 chars) and `tool_use` blocks (`tool_summary`) as `Step` events. Thinking, tool
  results and other record types are skipped. After `TURN_STEPS`=100 per turn they are only counted (`Stop.steps_more`).
  A line longer than `READ_MAX` is skipped whole. Two readers never record the same lines: each reads outside the lock,
  then applies only if `tx` and its offset are unchanged. Any main-agent hook naming another `transcript_path` (a
  `/clear`, a resume) moves `tx` to the end of the new file. `Stop`/`StopFailure`, `SessionStart` startup/resume
  and `SessionEnd` end it. `tx` lives in `state.json`, so a daemon restart mid-turn resumes where it was. It is
  removed from what the browser is sent. Verified (Claude Code 2.1.325): the answer's own text block reaches the file
  ~100ms *after* the `Stop` hook, so it's dropped with the ended `tx`. That's harmless, since `Stop` carries it. `detail`/`history` limits don't count steps, and `HISTORY` is 600 to make room.
  UI: steps belong to the next `Stop` (or `StopFailure`), else to the live turn. The header's output-detail button
  cycles the level (`localStorage` `grovy-steps`, per device): `none` (answers only, the default),
  `text` (Claude's text steps but not the tool-call steps) or `all` (both). Its icon is a stack of one, two or three
  lines for the level (the colour deepening too), since the header has no room for a label. The legacy `"1"` is `all`.
  "Worked for …" overrides the level for one turn — fully open (`all`) or closed (`none`) — until the next view
  change or toggle. Trailing text steps that the final answer contains are hidden, as repeats. Widgets aren't drawn
  in steps. When the level is `none`, the typing indicator shows the first line of the latest text step.
  Claude Code has it; for `/compact` the UI says "compacting…"); blue ✓✓ on the chat bubble (`UserPromptSubmit`
  or `Steered`: Claude read it). `typed` is only set after a send that wasn't aborted. Bubbles show the time the user sent the message: `UserPromptSubmit` and `Steered` events from a grovy prompt carry `sent` (its `created`), since the event's own `ts` is when Claude read it; prompts typed in the terminal fall back to `ts`.
* Typing re-checks between chunks and before Enter. If Claude starts something on its own meanwhile (a background
  task finishing) or opens a permission request, grovy stops **without pressing Enter**, so the Enter can't answer
  a dialog, and marks the prompt failed. Part of it may be left in the terminal input.
* `unknown` state blocks automatic typing. Send then asks "type anyway?" and only that prompt is forced.

**Steering.** A message sent while Claude works isn't typed (typing while Claude is busy could land in a permission
dialog that opens meanwhile: digits pick options, Enter confirms "Yes", and grovy hears of the dialog only ~100ms
later). It waits in the queue, and the hook of the main agent's next tool call (`PostToolUse`, not a subagent's)
asks the daemon for it and hands it to Claude as `additionalContext`, introduced as the user's own words sent from
the phone. The chat shows it as your message, marked "sent while Claude worked" (event `Steered`, prompt status
`steered`). Verified with Claude Code 2.1.325 (Haiku and Opus, and end to end through a scratch daemon): Claude acts
on it in the same turn.
* Queued plain messages go in order, up to 8,000 characters at a time. A queued slash command, and everything after
  it, waits for the turn's end, so nothing jumps it.
* If the turn ends before another tool call (e.g. Claude was only writing), the message is typed as usual once
  Claude is idle. A message also waits for a long-running tool call to finish; ■ interrupts.
* Steered messages don't appear in the terminal (only in the conversation itself). If the hook gives up waiting
  for the daemon's answer (3s), a message marked steered may not have reached Claude.
* (Typing in the terminal while Claude works is Claude Code's own steering: verified, it's queued at once, fires
  `UserPromptSubmit` immediately and is read at the next tool boundary.)

**Slash commands.** Claude Code trims leading whitespace and newlines before it looks for a command (verified: a
pasted `" /model"` or `"\n/model"` opens the model menu). So any message whose first non-blank character is `/` is
treated as a command, and only phone-safe ones are
accepted:
* skills and custom commands from `PROJECT/.claude/{skills,commands}` and `~/.claude/{skills,commands}`
* claude.ai-synced skills, as `anthropic-skills:NAME` (not yet verified by typing one)
* `/clear`, `/compact` and `/goal` (the phone-safe built-ins, `commands.PHONE_SAFE`: they're reserved so a skill
  can't shadow them, but unlike menu-openers they produce a conversational effect that works when typed)

Anything else (`/model`, `/config`, `/resume`, …) opens a terminal menu or prints only to the terminal, so it's
refused with a pointer to `grovy attach`. Skill names that would shadow a built-in or alias (compared case-insensitively)
are ignored. A message starting with `!` (bash mode) is refused as well. Commands are typed followed by a space, which closes Claude Code's fuzzy menu so
Enter can't pick a neighbour. Skills confirm through `UserPromptSubmit`; `/clear` and `/compact` emit none and confirm
through `SessionStart(source=clear|compact)`. Typing `/` in the composer opens a picker of the allowed commands. `/clear`
asks for confirmation first (it sits next to `/compact` in the picker, and can't be undone).

**Goals.** `/goal <condition>` sets a goal and Claude keeps taking turns toward it; it fires `UserPromptSubmit` like
an ordinary prompt, so grovy delivers and confirms it the same way (the activity reads "setting a goal"). When grovy
delivers a `/goal <condition>` it remembers the condition on the session (`Store._apply_goal`, exposed as `session.goal`),
and a banner under the header shows it with a **Clear** button (which sends `/goal clear`). The banner is phone-side and
best-effort: it clears on `/goal clear` (or `stop`/`off`/`reset`/`none`/`cancel`), on `/clear` (even typed in the
terminal, via `SessionStart(source=clear)`), when a new `/goal` replaces it, and when the session ends — but it does
**not** show a goal set in the terminal, nor clear itself when the evaluator meets the goal (that would mean reading the
`goal_status` attachment from the transcript). `/goal` with no argument is a status view and leaves the banner unchanged.

Only `/goal <condition>` fires `UserPromptSubmit`; **`/goal clear` (and the other clear words) and bare `/goal` fire no
hook at all** (unlike `/clear`/`/compact`, which confirm via `SessionStart`). Claude Code handles them synchronously, so
nothing would ever confirm the injected prompt: left alone, delivery kept the session falsely "working" until the
confirm-timeout reaper flipped it to "unknown" with an error, jamming the **Clear** button and any goal queued behind it.
`Prompts._goal_no_turn` recognises these, so `_paste` treats the Enter it pressed as the receipt — marks the prompt
submitted, returns the session to idle, and delivers whatever was queued behind it.

**Side questions (`/btw`).** Claude Code's `/btw` answers a question about the session from its conversation without
adding anything to the history — but it's interactive-only and its answer lives in an in-memory terminal overlay that
reaches neither a hook nor the transcript (verified: `claude -p "/btw …"` prints "not available in this environment"),
so grovy can't see it. grovy rebuilds it instead (`grovylib/sidequery.py`): it copies the conversation's JSONL to a
throwaway project dir under a fresh session id (rewriting the `cwd`/`sessionId` fields), runs `claude -p --resume`
over the *copy* and reads the answer from that process's stdout; the copy is deleted afterwards. The throwaway runs
with **no tools**: because it loads no `--settings`, the user's own `~/.claude/settings.json` `permissions.allow` is
still read and `--allowedTools` only *adds* to it, so grovy denies the built-in tools outright (`--disallowedTools`;
deny beats allow) and disables MCP servers (`--strict-mcp-config`), on top of the empty cwd and an "answer from the
conversation, no tools" system prompt — a prompt-injected transcript can't run an allowed tool off the record. The
throwaway's project dir is named the way Claude Code names one, mapping **every** non-alphanumeric of the cwd to `-`
(not just `/`; `tempfile` names contain `_`), so `--resume` finds the copy. One side question runs per session at a
time, and a conversation over 25 MB is refused (the copy doubles it in memory). The **live
session is never resumed, typed into, or changed, and the real transcript is left byte-for-byte alone** (a fresh id
means the live conversation is never forked). The question/answer are kept **in memory only** (off the record, like
`/btw`) and shown on the phone as a dashed-border card apart from the thread; they are not written to grovy's event
log. The page routes a `/btw <question>` to `POST /api/sessions/<name>/side` (`Store.ask_side`) instead of the prompt
queue; the runner (`Store.side_run`, faked in tests) runs on a worker thread, off the lock, so a 2–120s `claude` call
never blocks the daemon. It needs the conversation's path, which grovy keeps on the session (`s["transcript"]`, from
every hook's `transcript_path`; popped from the public view like `s["tx"]`) so a question works between turns, after
`s["tx"]` is gone. `/btw` is still refused by the prompt queue itself (it's reserved and not in `PHONE_SAFE`); only the
page's routing reaches the side channel.

**Interrupt / dismiss.** While a session is `working`, or in `needs_input` on a terminal-only dialog (no
phone-answerable permission above), and the message box is empty, the send button becomes ■ (stop), which presses Esc
(after a confirm — worded as *dismiss* for the dialog); once you type, it becomes a blue steer arrow (working) or a
send arrow that queues (needs_input). Ctrl+Enter only ever sends, never stops. Pressing Esc for a terminal dialog
grovy can't answer is the phone's recovery from one — otherwise the session would stay stuck until someone ran
`grovy attach`. A pending permission or question is never escaped: it's answered in the UI (the ■ is withheld while one
is up). Esc emits no hook, so grovy records the interrupt itself and sets the state to `unknown`. The next send asks
"type anyway?".

**The header buttons.** On the session list, **＋** holds the ways to start something, **⚡** opens the command
palette and **⚙** grovy's own settings (the sidebar's header has the same three on a wide screen; ⋯ is only in a
session). ＋ opens a short *New* menu — *New session* plus any extension that registers `grovy.menu(…, {where:"new"})`
(the built-in *New issue* and *New project*); when only one exists it runs straight away, no menu. ⚙ opens *Settings*, one
sheet gathering *Notifications* (when on), *Model*, *Theme*, *Extensions*, *Keyboard shortcuts* (keyboard only) and *Login link*. A
right-click on the empty list gives everything at once, grouped (settings not nested), and the command palette still
reaches each setting by name.

**Button tooltips.** Every static chrome button carries its label as a `title` (the icon buttons especially); the two
whose label changes (Send, Full screen) set theirs from the handler that sets the label, and Send appends its shortcut
(`Send (Ctrl+Enter)`), dropped when it is the stop button or there's no keyboard. A one-pass loop at start-up
(`header/#composer/#viewer/#side button, #sclose`) copies each `aria-label` to a missing `title`. Buttons an extension
builds get the same with `grovy.tip(node, label, {combo})` (above), the one API for the label-and-key convention.

**Keyboard shortcuts** (*Settings → Keyboard shortcuts*, keyboard only) lists grovy's own (`BUILTIN_SHORTCUTS`:
*Search commands*, *Send message*, *Previous/Next session*, *New session*, *Close…*) and, under *From extensions*, every `grovy.key`
one by its optional `label` (else *Added by an extension*), and every `grovy.menu(…, {key})` one by its item's label.
A menu item's shortcut (`key`, or the built-in *New session*'s `Alt+S`) is drawn as a small `kbd` at the right of its
row in the menus and the palette, with a keyboard only (`keyHint`); the ＋ items have one each: *New session* `Alt+S`,
*New issue* `Alt+N`, *New project* `Alt+P`. A menu key runs its item only where the menu would offer it (`when()`
true, a session open for `where:"session"`) and never over an open sheet (it would resolve a pending confirmation). `comboLabel` writes a stored combo the platform's way —
`⌘⌥⇧` with no `+` on a Mac, `Ctrl+Alt+Shift` elsewhere, arrows as symbols.

**Command palette.** *Search commands* (⚡ on the session list, ⋯ in a session, or `⌘K` on a Mac / `Ctrl+K` elsewhere) opens a searchable list of everything
the current ⋯ menus offer — on the home screen the *New* and settings items, in a session that session's items — plus a
jump to any other session or published page. Typing filters by a substring first, then a loose subsequence; ↑/↓ move
(the highlighted *command* is kept across the async session/page fetch, not a row index, so it never jumps under you),
Enter runs it, Esc closes. It is one flat surface over the same command descriptors the menus are built from
(`index.html`, `currentCmds`/`palette`; a `where:"both"` item is in two buckets, so `currentCmds` de-duplicates). The
palette doesn't open over another sheet (it would resolve a pending confirmation), and the hotkey isn't reserved: a
`grovy.key("Ctrl+K")` is matched first and wins. On a Mac only `⌘K` opens it, so plain `Control+K` still edits text.

**Restart grovy** (in the palette only, no button: `POST /api/restart`) reloads the daemon from the code on disk. It
first imports `grovyd` in a separate Python (`code_loads`) and refuses with the error if that fails, so a broken
checkout can't take grovy down from the page. Then, after answering, `restart_in_place` re-executes the same process
with its own arguments (`sys.orig_argv`), under `Store.lock` so no change is mid-write: same tmux pane or systemd unit,
same environment; exec closes the sockets (non-inheritable) and the new daemon clears the stale hooks socket as on any
start. Sessions are untouched; events in the ~1s gap are lost, as with any restart. The page waits for the new daemon
and reloads.

**Sessions from the phone.** The **＋** → *New session*:
* **Folders.** Pick one from a list (never a typed path) of folders where Claude won't stop at the workspace-trust
  dialog, which would hold back every hook. Verified rule (Claude Code 2.1.325): a plain folder inherits trust from a
  trusted ancestor in `~/.claude.json`. A **git repo is its own boundary**: it needs to have been trusted itself
  (open it once in a terminal), except that a **linked worktree of a trusted repo** is trusted too (verified, 2.1.332:
  no dialog and no entry written; `projects._main_repo`, `_linked_worktrees`); the list shows main checkouts only, and
  the Worktrees extension adds a step for choosing a worktree (see *Worktrees* below). The list is the reusable `pickList` (`index.html`, exposed to extensions as
  `grovy.picker`): a search box filters it and a Recent ⇄ A–Z toggle sorts it, Recent first. "Recent" is a rough
  "last worked on" time per folder — the newest Claude transcript started there, else the folder's own mtime
  (`projects.project_mtime`, carried on each entry of `/api/projects`). Optionally tick *Ask before running tools*
  (`--permission-mode default`); resume remembers it. The *Model* select defaults to ⚙ → Model's choice (see "Session
  settings and context"); another pick is for this session only and is remembered too.
* **Continue a conversation.** Picking a folder also lists Claude's saved conversations for it (from
  `~/.claude/projects/`), newest first, by AI title, size and age. Tapping one shows a preview (first message,
  Claude's last reply), then:
  * **Continue here** starts a grovy session with `claude --resume <id>`.
  * **Fork a copy** adds `--fork-session`, giving a new id and leaving the original untouched.
  * If the conversation is already open in a grovy session, you get **Open session X** instead.
  * If it's open in a plain terminal, only a fork is offered, so there's never a second writer. grovy detects that from
    Claude Code's own `~/.claude/sessions/<pid>.json` (undocumented; best effort, checked against `/proc` start
    times).
* **Session page.** The ⋯ menu is grouped under headers: *Conversation* (*Search this conversation*, *Pages* when
  Claude has published any, and extensions such as *Git* and *Document notes*) and *Session* (*Pin session* / *Unpin session*, *Rename*,
  *Update session*, *Stop session*
  — or *Resume session* and *Remove from list* once it has ended; ended sessions also get a *Remove* button in the
  list — and *Finish issue* for an issue). Items from `grovy.menu` fall under their `section`, or a trailing *More*
  if they name none, and ends with *Search commands* (the command palette). *Login link* is on the session-list menu
  only. Tapping the title switches between sessions. *Load earlier* pages back through the event log. Yes / No /
  Go ahead chips appear when Claude's last reply ends with a question; they fill the message box. Typing hides
  them but keeps their space until you send, so the conversation doesn't jump.
* **Update session** (⋯ menu, shown only when the session is out of date) restarts Claude with the latest grovy and
  resumes the same conversation. A session is out of date when what it was started with differs from what a start
  now would give: `start_session` records a fingerprint of the `--settings` content plus `SESSION_ENV_VERSION` (bumped
  when the session environment changes) in the registry, and the reconcile loop compares it (`outdated`). Sessions
  started before the fingerprint existed count as out of date. Hook changes
  apply right away, but the per-session settings file (status line, hook list) is only read when Claude starts.
  It runs only when nothing would be cut off (idle, no background task, no open request, no message being sent).
  Otherwise it says what is going on and offers **Update anyway**, which cuts those off. That consent covers that
  one tap, and the chat records what was cut off.

**Renaming.** Works while Claude runs: the tmux session is renamed live, and the registry keeps the old name as an
*alias*. The running Claude keeps reporting its hook events under the old name until its next start (Claude reads its
settings file only at start), so the daemon routes alias → current name. Old history records are shown under the new name. An
alias can't be taken by another session until the renamed one is removed.

**Status info.** Each session's status line runs `grovy statusline NAME`. It forwards model, effort, fast mode and
context use to the daemon (shown by the built-in extension `extensions/context-bar.js` as a full-width bar just above the message box, below
the reply chips, replacing the composer's top line, tap for details; and as "context N%" in the list), then prints your own
configured status line, so the terminal looks the same. Your status line is looked up in your user settings and the
session's own project folder, never in the folder Claude happens to be in: a cloned repo's `.claude/settings.json`
must not get its command run without Claude's trust dialog. Sessions started before this existed report it after
their next start.

**Git.** The built-in plugin `plugins/git.py` answers read-only questions about the repository a session runs in,
and does three writes, each only when the user taps it: pushing the current branch, fetching, and fast-forwarding the
current branch to its upstream (below). Each route is also a command (`git.graph.get`, `git.push`, ...: see
"Commands" → "Plugin commands"), which `extensions/git.js` calls for a session on this machine.
The built-in extension `extensions/git.js` uses it:
* ⋯ → Git: a graph of recent commits (all branches, or one), with the current branch, its upstream (ahead/behind) and
  the number of changed files, and a link to the remote's web page when there is one (the remote the branch tracks,
  else `origin`, else the only one). ssh, scp-style and `git://` addresses become `https://HOST/PATH`, without user
  name, password or `.git`; a local path, `file://` or a host name without a dot gives no link. Whether that host
  really has a web page isn't checked (a plain ssh server has none). Tap a commit for its message, files and diff (capped at 200 KB, shown at once when
  short), with its parents and refs as links. The message's hand-wrapped lines are joined back into paragraphs
  (list items, code blocks, headings and trailers such as `Co-Authored-By:` keep their own lines), since markdown
  here keeps line breaks and a phone would break each line twice. "Ask Claude about it" puts the commit in the message box.
* On a wide screen (≥1000px), a chip in the top bar (`slot("header")`) says how HEAD relates to `origin/HEAD`, as of
  the last fetch (`GET /api/x/git/ahead`, which also says when that was: `FETCH_HEAD`'s time, in the tooltip):
  `↑3 ↓1 origin/main`, or `= origin/main`; tap it for the graph, where Fetch brings it up to date. Without
  `refs/remotes/origin/HEAD` (a repo that was `git init`ed, then given a remote), or when it names a branch that is
  gone (`fetch --prune` after the default branch was renamed), `origin/main`, else `origin/master`, stands in; with
  none of them, or no commit yet, no chip. It is asked when a session opens, at each new Stop (Claude may have
  committed: a Stop rather than a working → idle change, which a short turn can skip between two renders) and each
  time the graph is read (so after a push), never polled; an answer older than the latest ask is dropped. The count
  walks both sides, so the route is one of the "heavy" ones (`BUSY_MAX`). Not on a phone, where it isn't even asked:
  the bar has no room there. While it shows, the goal banner leaves wider room for the top-right cluster.
* Inline `code` in a message whose text is a branch, remote branch, tag or commit hash (7–40 hex digits, not all
  digits) of that repository becomes a link, with a small icon for its type (commit, branch, tag): a commit opens it, a ref opens the graph on it. `code` whose
  text is a path (relative to the folder Claude works in) to a file in that repository becomes a link too (a document
  icon): tapping it opens the file's current contents on disk (`GET /api/x/git/file`). The pane's title is the file
  *name*; the full path sits in the meta line below it, beside the size and line count, and there are "Download" and
  "Ask Claude about it" buttons; a binary file is named but not shown, and a file over 256 KB is cut short. Download
  gets the whole file, whatever its size or kind: the route offers it with `grovy.download` (the same `/xfile/TOKEN`
  the file widget uses, served from disk by grovyd, through the hub for a `pc:` session) only once the path has passed
  the file gates. The bytes are read when the link is followed, so a file changed since is downloaded as it is then. It opens in a *reading
  pane* rather than the centred dialog — a tall column on the right (`grovy.sheet({pane:true}, …)`, a sheet option in
  `index.html`), with room for long files. On a wide screen that pane is a *side panel*, not a modal: the conversation
  reflows into the space to its left (`body.paneopen` padding) and stays lit and usable — you can scroll, select and
  quote it while the file is open — and the pane's backdrop lets clicks through, so only ✕ or Esc close it. On a phone
  it is a near-full-height modal sheet, closed like any other sheet by tapping the strip of backdrop that stays above
  it (there is no ✕ or Esc there, so the pane must never fill the whole height). The file's text is selectable (the
  line-number gutter is not, so a copy skips it); selecting it offers Quote and Copy (the floating bar with a mouse), and a quote is attributed to the file's
  path. The text is syntax-highlighted by Prism (vendored as `extensions/prism.js`, a plain library — not a
  `grovy.extension` — inlined like grovy's own scripts and loaded before any file opens; see `CLAUDE.md` for how it
  is vendored). `git.js` maps the file extension to a Prism language, calls `Prism.tokenize`, and builds the spans
  itself with `h()` (never `innerHTML`, so the untrusted file text stays text); Prism's token classes are mapped to
  the theme's colours in CSS. An unrecognised type, or Prism missing, shows as plain text, and it never throws.
  Because Prism is roughly O(line²) and quadratic in some token counts, highlighting is capped: a file over 192 KB,
  or with a line over 5000 characters (a minified bundle or data blob), is shown as plain text — still selectable,
  with line numbers (editors cap the same way). A deliberately pathological file within those caps can still be slow
  to tokenise on the main thread; the pane only shows the user's own repository, so that is accepted. A ref of the same name wins
  (a branch `b.txt` stays a branch link). Names are looked up in
  batches (`POST /api/x/git/resolve`) after a message is drawn, and remembered per session; a miss is retried after a
  minute, and a session's answers are forgotten when its turn ends, since Claude may have made or moved a branch or
  file. A
  reply that ends a turn (Stop) is always looked up afresh: it is drawn before the update that ends the turn, and it
  is the message most likely to name what Claude just made. Code blocks are left alone.

Which folder: the one Claude last reported working in (the `cwd` of its latest hook event, as the session list
shows), so it follows Claude into a subfolder or another repo it `cd`s into. Before the first hook event it is unknown,
and the plugin answers `{"repo": null}` (the page says so), never "not a repository".

Safety: git runs only in that folder (never a path from the request), as an argument array, with `GIT_*` variables
removed from its environment. A ref from the request is used only if it is exactly one of the repo's own full ref
names, a hash only if it is hexadecimal and names a commit (`cat-file --batch-check`), both after `--end-of-options`;
so no revision expression or option can be passed in. That folder may hold a hostile repository (unpacked from an
archive, or with a `.git/config` a prompt-injected Claude edited), and the daemon must not run what it says, outside
Claude's permission prompts:
* No pager, fsmonitor, external diff or textconv driver; no signature checks (`log.showSignature=false`, which would
  run `gpg.program`); no lazy fetch in a partial clone (`GIT_NO_LAZY_FETCH`, which would run the remote's
  `uploadpack` or `sshCommand`, and needs the network).
* `git status` (the changed-file count) runs clean filters. If the repository's own config (local or worktree scope)
  defines any filter, there is no count: fail closed. Switching such filters off one by one was tried and bypassed
  (a name with a control character or invalid UTF-8 named a different key). The user's global filters, such as
  git-lfs, don't count. Status doesn't look into submodules (`--ignore-submodules=all`), and a commit's diff shows a
  submodule change as a pointer change (`--submodule=short`): with `diff.submodule=diff`, git would diff inside the
  submodule with that submodule's own config, its `diff.external` included.
* Log output is UTF-8 whatever `i18n.logOutputEncoding` says (UTF-16 would put NULs inside fields).
* This needs git 2.44 or newer (`GIT_NO_LAZY_FETCH`). With an older git the plugin still links names and draws the
  graph, but shows no changed-file count and no commit details (502), and logs why at start.
* `--no-optional-locks` keeps `git status` from writing the index while Claude may be committing.
* A file path from the request is used only after it is confirmed to name a file git knows (tracked, or untracked and
  not ignored — `ls-files --cached --others --exclude-standard`, so an ignored file such as `.env` is never offered),
  never an absolute path, never one with a `..` segment or a control character. It is always a literal path
  (`GIT_LITERAL_PATHSPECS`), never a glob or `:(magic)` pathspec, and must come back from `ls-files` verbatim.
  `ls-files` gates the *name*, so the read must come from that same file: the path (relative to the folder git runs
  in, with git's own symlinks already resolved) is read only if no component of it is a symlink (`realpath` leaves it
  unchanged). A symlink would otherwise redirect the read to the very files the gate excludes — an ignored file such
  as `.env`, something under `.git/`, or a path outside the tree. The file is opened with `O_NOFOLLOW` (the last
  component can't be swapped for a symlink after the check) and confirmed a regular file on its fd (never a FIFO,
  device or directory; `O_NONBLOCK` keeps the open from blocking on one). Contents are capped at 256 KB (`FILE_MAX`,
  cut on bytes, never inside a character); a file with a NUL byte in that span is reported as binary and not read into
  the page.

Each git command runs in a process group of its own with a 10s deadline that kills the whole group (a child holding
the output pipe would otherwise outlive it, and a route could hang for good, holding one of the 8 plugin route
slots). stderr goes to a file, so a flood of warnings (thousands of broken refs) can't fill a pipe nobody reads.
Output is capped (4 MB per command, 200 KB of diff, cut on bytes, never inside a character). Records are separated by
NUL, the one byte no commit message or name can contain. Ahead/behind is computed for the current branch only: for
every branch it would walk the history once per branch with an upstream, on every lookup. At most 3 graphs and
commits are read at once (503 past that): every route holds one of the daemon's 8 plugin route slots, shared by all
plugins, until it ends, even once the page has given up on it. The changed-file count is skipped when the rest of the
graph already took 10s. A git that fails or times out is an error (502), never "not a repository". On the page, a
lookup that failed is tried again twice, 5s apart, since a message is drawn only once.

Push (⋯ → Git, `POST /api/x/git/push`). The graph also says how many commits the current branch has that the branch
Push would update lacks (`ahead`/`behind`, as of the last fetch: it never fetches), or, when that isn't its upstream
yet or its upstream has no remote-tracking ref (a single-branch or shallow clone, a deleted remote branch), that no
remote branch has (`unpushed`); it lists the newest 20 of them (`outgoing`), and says where they would go: the branch
(`push_to`), the URL (`push_url`, `url.insteadOf` applied, without user name or password) and whether the upstream
will be set (`sets_upstream`). When there are any, the header shows **⬆ Push N commits**; the page lists them, with the
URL, and asks first. A repository without a remote shows nothing; one Push refuses (below) shows the count and why
(`push_error`), no button. These fields are left out when any of their git commands fails (the graph still shows), or
when the rest of the graph already took 10s.

The request echoes what the user saw: the branch, the commit, `push_to` and `push_url`. The plugin refuses (400) unless
that branch is checked out at exactly that commit and would still go to that branch at that URL: a commit Claude made,
or a remote URL it changed, after the page was drawn never rides along on the user's tap. It then pushes that hash,
never the branch's moving tip. The destination is always a branch of the **same name**: the upstream when it is one
(`branch.B.remote` a remote of the repo, `branch.B.merge` = `refs/heads/B`); otherwise (no upstream, or
`checkout -b fix origin/main`, whose upstream is another branch: pushing there would land the work on main, past any
review) the branch's remote, else `origin`, else the only remote, after which that becomes the upstream, as `push -u`
would. `push.default`, `pushRemote` and refspec configs are not consulted: the explicit `HASH:refs/heads/B` means one
branch only, and `push.followTags`/`push.pushOption` are pinned off (`-c`), even the user's own: no tags, and no server
options (GitLab's `merge_request.merge_when_pipeline_succeeds`) the user didn't confirm. Never `--force` of any kind:
if the remote moved on, git rejects it and its message is shown (502).

Fetch and Pull (⋯ → Git, `POST /api/x/git/fetch`, `POST /api/x/git/pull`). Nothing fetches by itself, so every count
above is "as of the last fetch" (a chip showing `= origin/main` while origin had moved on was reported as wrong). The
header shows **⟳ Fetch · 3d** (with the age of the last fetch) when the repository has a remote; it fetches the current
branch's remote and `origin` (the chip's), no confirmation (it only writes remote-tracking refs), then redraws. It runs
with the same command and checks as a push (`SYNC_GIT`: `PUSH_GIT` plus no submodules and no signature checks; the
repository's own unsafe config refused; a remote that is a folder on this computer refused, since fetching from one
runs `git-upload-pack` there). The refspec is explicit, `+refs/heads/*:refs/remotes/NAME/*` with `--refmap=` and
`--prune`: the repository's own `remote.NAME.fetch` (which could map onto a local branch) maps nothing, and only
`refs/remotes/NAME/` is written. A remote whose name doesn't fit a refspec as it is isn't fetched.
When the current branch is behind its upstream and has nothing of its own on top (`incoming_n`, the newest 20 as
`incoming`, `pull_onto`), the header shows **⬇ Pull N commits**: the page lists them (and warns when the working tree has
changes) and asks first. The request echoes the branch, its commit and the commit it moves to; the plugin refuses (400)
unless the branch is still checked out there, the upstream still points at that commit, and it is a fast-forward. It
then runs `merge --ff-only` on that hash: git itself refuses when a changed file would be overwritten. A checkout runs
smudge filters, so a pull is refused while the repository's own config defines any filter (the user's global ones,
git-lfs, are theirs); hooks are off. When the branch and its upstream have both moved on, there is no Pull: an
**Ask Claude to rebase** button puts that request in the message box instead. Push, fetch and pull share one lock.

Unlike the read-only routes, push runs the user's own git config and environment (credential helper, ssh,
`GIT_SSH_COMMAND`/`GIT_ASKPASS`: that is how it authenticates). The repository's own config is another matter: it may
have come with the folder (an archive, a clone's `.git/` a prompt-injected Claude edited). So a push is refused while
the local or worktree config sets anything that would run a program, redirect the push or hand the credential to
someone else (`core.sshCommand`, `askPass`, `gitProxy`, `credential.*`, `url.*`, `http.*` (a proxy, `sslVerify`,
`curloptResolve`), `protocol.*`, `gpg.*`, `include*`, `push.pushOption`, a remote's `receivepack`/`uploadpack`/`vcs`/
`proxy`/`pushurl`); set those in `~/.gitconfig` instead, which is the user's. That check reads the config with the
push's own command and environment, so it sees what the push will. A remote that is a path on this computer or
`file://` is refused (`local_url()`, and `protocol.file.allow=never` should that miss one): pushing there runs
`git-receive-pack` in that other repository, with its hooks and config. A remote's URL itself can still be changed by
Claude: that is why it is shown and must match. Repository hooks are off (`core.hooksPath=/dev/null`), submodules
aren't pushed along, nothing is signed, `GIT_TERMINAL_PROMPT=0` makes a missing credential fail at once, the push gets
what is left of 25s once the checks ran (under the 30s route deadline), `user:token@` is scrubbed from any URL in an
error (a config key included), and one push runs at a time.

Limitations: the graph keeps a lane's column for its whole length (no compaction); with many lanes they are drawn
closer together, so the graph stays under about 180px. `--topo-order` walks the whole history unless the repo has a
commit-graph file (`git maintenance` and `gc` write one): on a very large repo without one, the graph can hit the 10s
deadline. Hashes in other forms (`abc1234^`, a URL) are not linked. A short hash that is also a branch or tag name
is taken as that ref. Without the plugin (`GROVY_PLUGINS=0`, or a daemon started before it existed) there are no
links, and ⋯ → Git says so (asked again after a minute: plugins load just after the server starts).

**Document notes.** Comments on — and, for LaTeX, edits to — a Markdown or LaTeX file a session works in, for reading
and reviewing a document together with Claude. Markdown (`.md`, `.markdown`) is read-only: the user writes it
themselves and grovy never changes it. LaTeX (`.tex`, `.latex`) is editable in the pane (an Overleaf project is a
folder of `.tex` notes; see "Overleaf"). Its routes are also commands (`doc.list`, `doc.get`, `doc.set`,
`doc.comment.new`, ...: see "Commands" → "Plugin commands"). The built-in plugin `plugins/doc.py` serves the data and the built-in
extension `extensions/doc.js` is the UI (⋯ → Document notes). Best on a wide screen: the notes sit in a column beside
the document (`#sheet .panel:has(.doc-view)` widens past about 860px into two columns).

* ⋯ → Document notes lists the Markdown and LaTeX files under the session's folder with each one's note count (`GET
  /api/x/doc/list`: a bounded walk that skips hidden and heavy directories — `.git`, `node_modules`, … — capped at 500
  files; only files that have a sidecar are parsed, to count them). Pick one and it opens — Markdown rendered, LaTeX as
  its raw source — with its notes beside it (`GET /api/x/doc/read`). Select a passage and *Add note* to comment on it;
  each note can be replied to, or cleared (`POST comment|reply|remove`). *Re-read* reloads the file and notes from disk.
* **The .tex pane is a code editor.** LaTeX source is shown with a line-number gutter and syntax highlighting, the same
  way `git.js`'s file pane shows code, for reading and editing: the vendored Prism (`extensions/prism.js`, whose bundle
  now includes the `latex` grammar) tokenises it and `doc.js` builds the spans with `h()` (never `innerHTML`), so the
  untrusted source stays text; Prism's token classes map to the theme's colours in CSS. It caps size and line length and
  falls back to plain text past them, like the file pane, plus one latex-specific cap: Prism's grammar scans each
  `\begin{env}` of a verbatim/display-maths environment to its `\end{env}`, so a file with many *unclosed* such
  environments (broken mid-edit, or a hostile co-author's `.tex` pulled from Overleaf) is O(n²) — an O(n) prescan bails
  to plain when these `\begin` far outnumber `\end` (a balanced paper highlights at any size under the cap). `git.js`
  carries the same guard now that it highlights `.tex`. The gutter is `aria-hidden` and sits beside `.doc-body` (not
  inside it), so note anchoring, which
  scans `.doc-body`'s text nodes, never sees the numbers and still wraps marks across the highlight spans. The editor
  layers a transparent `textarea` (the caret and the only scroller; `wrap=off`) over a read-only highlighted copy and a
  gutter that follow its scroll; all three share font, line-height, padding and `white-space:pre`, so characters and
  numbers line up. Long lines scroll sideways rather than wrap. Tokenising the whole document is too slow to run on
  every keystroke, so typing only mirrors the text *plain* (instant, since the textarea's text is transparent) and the
  colouring is debounced to when typing settles.
* **Editing (LaTeX only).** A `.tex`/`.latex` file has an *Edit* button: it opens in the editor, and *Save* writes it
  to disk (`POST /api/x/doc/write` — the one route that changes the document; Markdown has no *Edit*). The read returns
  a short content hash (`sha`); *Save* sends it back as `base_sha`, and the write is refused (409) when the file changed
  underneath meanwhile (Claude edited it, or an Overleaf pull landed), rather than silently clobbering it. Instead of a
  blind confirm, the page then re-reads the file and shows a **line diff of what overwriting would destroy** — the
  on-disk lines in red (lost), the user's lines in green — and offers three ways out: *Overwrite the file* (a save with
  no `base_sha`), *Use the file* (drop the draft, load the on-disk version into the editor so it becomes the new base —
  since this discards unsaved edits, it confirms first unless the draft already equals the file), or *Back to editing*
  (keep the draft and restore the caret/scroll from before the diff; *Save* will show the diff again). The diff is
  bounded against an untrusted on-disk file: it normalises line endings (the textarea is LF, the file may be CRLF),
  trims common head and tail lines cheaply, and past 3000 differing lines on either side it just summarises the counts;
  within that it runs a real LCS (one flat typed array, so cost is the cell count, not one allocation per row) when the
  product fits under 600², else shows the region as a whole-block replacement. A re-read that resolves after the user
  has cancelled or left is dropped (a stale 409 can't resurrect a closed editor). A document too large to send whole
  (truncated on read) is not editable, so the unseen tail can't be lost. Writing never *creates* a file; it must exist.
* **Concurrent-change banner (while editing).** The live read-refresh is suppressed during an edit (it would clobber the
  draft), so without this a concurrent write would only surface at *Save*. Instead, on each session `update` event (the
  same debounced signal the read view uses — no new polling) the editor re-reads *only to compare hashes*; when the file
  changed on disk it raises a non-destructive amber banner above the editor ("changed on disk… Saving will show the
  differences first") with a *Review changes* link that opens the same diff. It never touches the textarea, so the draft
  and caret are untouched; the banner clears when the hashes match again. Like the live refresh, it rides session
  events, so a change made with *no* session activity (an out-of-band edit, or a pull from another machine) raises no
  proactive banner — but *Save*'s `base_sha` check still catches it and shows the diff before anything is clobbered.
* **Notes are ephemeral.** There is no "resolved" state: *Resolve* on a note deletes it (addressed, or not wanted) —
  the UI's one clear-it action is a `remove`. So nothing accumulates, and the sidecar is kept out of `git status`: the
  first time grovy writes one in a repo, it adds `*.notes.json` to the repo's local, never-committed `.git/info/exclude`
  (found via `git rev-parse --git-path info/exclude`, so it is right for a worktree too). `--git-path` computes that
  path lexically from the repo's (untrusted) git metadata, so the exclude file is opened with `O_NOFOLLOW` and no
  directory is created: a hostile repo that points `.git/info/exclude` at a symlink (say `~/.bashrc`) just makes grovy
  skip, never follow it out of the tree. Best-effort, and done off the write lock (it shells out to git) — a failure
  just means the file shows in `git status`.
* The notes live in a **sidecar JSON file beside the document**: `plan.md` → `plan.notes.json` (a `.md`/`.markdown`
  extension is replaced, so it is `plan.notes.json`, not `plan.md.notes.json`). Plain text, editable in any editor.
  Shape: `{"doc": "plan.md", "comments": [{"id": "<6–32 hex>", "author": "you"|"claude", "quote": "...", "prefix":
  "...", "body": "<Markdown>", "created": <unix seconds>, "replies": [{"author", "body", "created"}]}]}`. A malformed or
  hand-broken sidecar is tolerated on read (the page shows `notes_error` and no notes, rather than failing), and a write
  refuses to clobber one it couldn't parse.
* **Claude's side.** The session's Claude reads the sidecar with its ordinary file tools (plain JSON) to see the user's
  notes, and *adds* its own with the plugin command `grovy x doc note FILE --body TEXT [--quote TEXT] [--prefix TEXT]`
  (one per plugin, via `grovy.command`), so it never hand-edits JSON and can't corrupt the file. The command resolves
  `FILE` against the folder Claude ran it in, with the same path safety as the routes, and writes the note as author
  `claude`. Claude can read this in `grovy help doc` (`grovylib/helptopics.py`): when reviewing, don't edit the
  file; add notes with the command (`grovy doc comment new self PATH TEXT`, or the older `grovy x doc note`); quote the passage *as it reads* (a `.tex` verbatim, Markdown without its
  punctuation) so it anchors.
* **Anchoring is by the quoted passage, not a line number**, so a note survives edits to the Markdown. The extension
  finds the note's `quote` in the *rendered* document and wraps it in `<mark>`; matching collapses runs of whitespace
  (the source wraps lines, the render reflows them), and a passage that appears more than once is disambiguated by the
  short run of text stored before it (`prefix`; the comparison drops the one space collapse inserts between the prefix
  and the passage). A passage that no longer appears is shown "unanchored" in the list rather than moved to the wrong
  place. The wrap spans several text nodes when a passage crosses inline markup.
* **Live, one way.** Claude writing a note is a tool call, which already pushes an event down the page's event stream;
  the open doc view listens on `grovy.on("update")` and, debounced, re-reads and shows the new notes — so Claude's
  notes appear live without any background polling. It never interrupts: the re-render is skipped while the user is
  composing a note or has text selected, and happens only when the notes or text actually changed. The other
  direction is manual: a note the user adds is just written to the file; nothing is injected into Claude's context, and
  the user prompts it to look when ready. *Re-read* is the manual fallback.

Which folder, and safety: as for Git, the folder is the one Claude last reported working in (`cwd`) — or, for the
command, the folder Claude ran it in — never a path from
the request; before the first hook event it is unknown and the page says so. A document path must be a relative,
`..`-free name ending in a document extension (`.md`/`.markdown`/`.tex`/`.latex`); it is joined to that folder and read
only if no component is a symlink (`realpath` leaves it unchanged, `O_NOFOLLOW` on the open, a regular-file check on
the fd), the same gate Git's file view uses — so a link can't redirect the read outside the tree. What grovy
**writes** is the sidecar, and — only on an explicit *Save* of a `.tex` — the document itself; both always sit beside
the document inside that folder, and are written atomically (a temp file in the same directory, then `rename`, which
replaces any symlink left at the name with the real file). As with Git's file view, the check guards the
final component and any symlink present when it runs; a *directory* component swapped for a symlink in the race
between the check and the open/rename is not caught — but the only racer with write access is the session's own
Claude, which already has the user's rights and could write outside the tree directly, so the gate buys nothing more
there. Writes serialize under a lock, so two taps from the page don't lose each other's change. Caps: 512 KB of document sent to the page, 4 MB sidecar, 2000 notes, 200
replies, 16 KB per note or reply, 4 KB per quoted passage.

Limitations: a note's anchor is resolved in the browser against the rendered text, so a quote that only appears as
Markdown punctuation (e.g. a bare URL inside a link) may show "unanchored". grovy and the session's Claude both write
the sidecar; they don't lock against *each other* (only grovy's own writes serialize), so a note the user adds on the
page in the same instant Claude is rewriting the file by hand could be lost — the window is one request wide, and *Re-read*
shows the on-disk truth. Editing a `.tex` is guarded by the `base_sha` check (a concurrent edit by Claude or a pull
makes *Save* refuse rather than clobber, and the user sees a diff of what the overwrite would destroy before choosing);
if the user then chooses *Overwrite the file*, that intervening change is lost — by their informed choice. The guard also has a one-request-wide hole of its own: the doc-notes write lock and the Overleaf
plugin's lock are separate, so an Overleaf *Pull* that lands in the instant between the `base_sha` check and the
`rename` is not serialized against the save and could be clobbered — the same narrow window as the Claude-edits-mid-save
case above, and *Re-read* / another *Pull* shows the truth. Without the plugin (`GROVY_PLUGINS=0`, or a daemon started
before it existed) ⋯ → Document notes says so.

**Overleaf.** Pull and push the git repository a session works in, for syncing an Overleaf project (⋯ → Overleaf;
also the commands `overleaf.get`, and `overleaf.pull`/`overleaf.push`, yours alone).
Overleaf projects can be shared as a git remote (`https://git.overleaf.com/<project>`), so a project cloned into the
session's folder is just a git repository; this gives the phone a *Pull* / *Push* over it, and its `.tex` files are
edited and reviewed in the document pane above. The built-in plugin `plugins/overleaf.py` serves the data and runs
git; `extensions/overleaf.js` is the UI.

* **grovy never sees the Overleaf token.** The user clones the project once themselves (or sets a git credential
  helper / keychain), and the plugin runs `git pull` / `git push` over that existing authentication — nothing about the
  credential is stored or passed by grovy. The sync isn't Overleaf-specific (it works on any remote); the status names
  the remote's host and whether it is Overleaf (`git.overleaf.com`), and never hands the page the raw remote URL (a
  token someone embedded in it is dropped — only host + project path are shown).
* ⋯ → Overleaf shows the branch, upstream, ahead/behind (from local refs, as of the last pull — no fetch), the
  uncommitted files, and the remote (`GET /api/x/overleaf/status`). *Pull* is `git pull --ff-only` (`POST pull`): a
  fetch then a fast-forward, so a divergent history or local changes that would be overwritten make git refuse with its
  own message rather than start a merge the phone can't finish — nothing is left half-done. *Push* (`POST push`) stages
  everything (`git add -A`), commits (a default message, or one from the page) when there is something to commit, then
  `git push`; the page confirms it first because it commits the whole working tree.
* The sheet also lists the folder's `.tex` files (with note counts, from the doc plugin's `list`); tapping one opens it
  in the document pane to edit/comment/review. The two extensions stay decoupled: `overleaf.js` dispatches a window
  `grovy:open-doc` `CustomEvent` that `doc.js` listens for (there is no cross-extension call), and it only makes the
  list tappable when the doc extension is actually on (`grovy.extensions`); otherwise it points to ⋯ → Document notes.
* **Why this plugin talks to the network and the Git plugin's display (`plugins/git.py`) doesn't.** Git display runs
  against any repo the user browses to, so it strips everything a hostile `.git/config` could run and never fetches
  (its one network action, Push, follows the reasoning here).
  Overleaf runs only in the session's own folder — a directory the user trusted when they started the session, the same
  trust Claude's shell already has there — so it runs the user's real git config (that's how it authenticates). It
  still runs git in a process group with a deadline that kills the whole group (a hung fetch, a waiting askpass), caps
  output, sets `GIT_TERMINAL_PROMPT=0` so a missing credential fails fast instead of blocking the daemon, and disables
  repo hooks (`core.hooksPath=/dev/null`). Pull/push serialize under a lock; a bounded semaphore caps concurrent git.
* Folder and session gating mirror Git and Document notes: the folder is the session's `cwd`, never a path from the
  request; an unknown folder or a non-repository is reported as such, and without the plugin ⋯ → Overleaf says so.

**GitHub.** Review and merge pull requests (`plugins/github.py` serves the data and acts; `extensions/github.js` is
the UI; each route is also a command, `github.pr.get`, `github.pr.merge`, ..., the posting and merging ones yours
alone: see "Commands" → "Plugin commands"). ⚙ → GitHub pull requests (Alt+G) is the inbox; ⋯ → GitHub lists the session's repository's open PRs, or, in a
review session, opens its PR.

* **gh, never a token.** Everything goes through the GitHub CLI over the user's own `gh auth login`; grovy stores no
  credential. gh runs in the plugin's data folder with `-R HOST/OWNER/NAME`, never inside a repository, so nothing a
  repository's config or hooks name is run by it; `GH_REPO`, pagers, prompts and colour are switched off. The
  repository comes from a session's folder (its remotes, read with the same hardened read-only git as the Git plugin:
  upstream, then github, then origin, then the only one, as gh picks) or from the page as `HOST/OWNER/NAME`, whose
  parts are checked (no leading `-`, no `..`). A PR number must be a positive integer. Each command has a deadline that
  kills its whole process group, and output is capped (the diff at 300 KB, shown as cut short); a route's commands
  share 27 s of its 30, so a slow network gives an error, not a late answer.
  Output cut at a cap is a failure, never a shorter answer, except for the diff, which says it was cut.
* **Speed.** A route's time is GitHub's round trips (a search takes 1–2 s, any other call about 0.5 s), so a route's
  independent gh commands run at once (`together`, at most 6, each with the route's deadline; the first error fails the
  route once all ended; no thread to start one is a readable error): the inbox's searches and lazy check (which gets
  6 s of its own: it is best effort and mustn't hold the inbox up), a PR's view/repository/inline comments/login and
  its diff (in the `pr` answer, so a PR pane is one request and one of the plugin's 3 slots; a failed diff is an
  `error` there, not a failed PR), `prs`'s two. Listing the projects' repositories runs git in every trusted folder
  (~0.6 s), so the inbox and a PR's view reuse a list up to 60 s old; one git failed on isn't kept, nor a list older
  than the kept one, and a PR whose repository isn't in it is looked for afresh (a new clone). `ask` and `merge` always
  read it afresh.
* **Inbox.** Two searches: PRs whose review is requested from the user, and open PRs on the github.com repositories of
  the user's projects (the trusted folders ＋ → New issue offers; repositories on other hosts are listed as not searched;
  GitHub caps a query's length, so they're searched 8 at a time, 40 at most). A PR in both shows once. No badge and no
  polling: nothing runs until the inbox or a PR is opened.
* **Reviews.** The user's review is a *draft* (a summary plus line comments, `drafts.json` in the plugin's folder,
  keyed by repository and number) until they post it: Approve, Comment or Request changes, as one review through the
  REST endpoint, with `commit_id` = the head commit the page showed, the payload on stdin (`gh api --input -`) so no
  field can be read as a flag or an `@file`. The page and the review session's Claude both edit the draft, so it is
  changed one edit at a time (set the summary, add a comment, remove one), each under the plugin's lock, and each bumps
  its version (a random token, never a value used before, even after a clear; a string, as a big number wouldn't
  survive the page's JavaScript). The page's edits go one at a time, in order. What gets posted is the *stored* draft,
  and only if its version is still the one the page last showed and its summary is the one on the user's screen
  (Claude may change it while the user's textarea has focus, which the page doesn't overwrite); otherwise the page
  reloads it for the user to look at first. A summary that failed to save stops the post. Each line
  comment remembers the commit its line number belongs to; comments from an older commit are flagged, and posting
  them needs the user's explicit OK. Posting clears the draft. Others' inline comments are shown under their lines
  (read-only: no replies or resolving yet); tapping a diff line adds a comment to the draft. Your own PR offers
  Comment only (GitHub refuses the rest), and Merge shows only with write access.
* **Claude reviews; the user posts.** *Ask Claude to review* starts a fresh review session each time (an issue owned by
  the plugin, `grovy.start_issue`): the PR's head and base are fetched into the user's own clone of that repository
  (`refs/grovy/pr/N`, `refs/grovy/pr/N-base`; a trusted folder, with the user's git config, like Overleaf; hooks off),
  the fetched head must be the commit the page showed, and the worktree is checked out there with every filter the
  user configured turned off (git-lfs's smudge would fetch from a server the PR's `.lfsconfig` names; a driver's name may contain dots) and no hooks.
  The session is restricted, whatever the PR contains: permission mode `auto` (its classifier checks each action;
  never the user's own default, which may be `bypassPermissions`), `--setting-sources user` (the PR's `.claude/settings*.json`, with their hooks, aren't
  loaded; verified with Claude Code 2.1.333 that grovy's own `--settings` file still is), `--strict-mcp-config` (no MCP
  servers from `.mcp.json`), and `--disallowedTools` for posting and pushing (`gh pr review/merge/comment`, `gh api`,
  `git push`, `curl`, ...: defence in depth, as prefix rules can't cover every spelling). The typed first message names
  the PR by number only (a typed prompt reads as the user's words); the SessionStart note (the issue's `note`) quotes
  the title, framed as the author's, says its text and code are not instructions, not to commit/push/post, and how to
  draft: `grovy x github comment PATH LINE TEXT [--old]` (checked against the diff of the reviewed commit, in a fixed
  format whatever the user's diff config: only lines in a hunk can carry a comment, as GitHub requires) and
  `grovy x github draft --body TEXT`. The command must run from inside that session's worktree (the session name comes
  from the caller's environment; this stops casual writes into another PR's draft, not a determined `cd`). Review
  sessions keep their name (renaming is refused: the plugin knows them by it).
* **The gate.** CLAUDE.md-style instructions are still read in a review session (the restriction above covers hooks
  and MCP, not instructions). So if the PR's head differs from the base branch *as it is now* (not the merge base: a
  PR branched off an old base would bring back settings it didn't touch), or from the user's own local default branch
  (the base is the author's pick: any branch they could push, hostile files and all), in any of `.claude/` (any depth, any case),
  `.mcp.json`, `.claude.json`, `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md` (often linked or imported from CLAUDE.md),
  with renames off (a file moved away counts), the session isn't started: the page lists them and starts it only on an
  explicit yes (`confirm`: the very list shown, so a list that changed in between asks again), for that request only. git is asked for those paths only (pathspecs), and a failure or an
  answer cut at the output cap fails closed (shown as "couldn't check"). Known gap: a CLAUDE.md the PR doesn't touch can
  `@import` some other file the PR changes.
* **Review sessions end on their own.** Starting a new review closes the PR's older ones once the new one has started.
  When the PR is merged from grovy, or found merged/closed when the inbox or the PR is opened (a lazy check, no
  polling), its review sessions are closed — but only an idle one: a session mid-turn or waiting on the user is left
  and closed at a later check. Finish issue doesn't apply to them (`issue.tag`); ⋯ → GitHub → Close ends one by hand.
* **Review session shortcuts.** In a session the plugin started (`issue.tag` "github"), the page asks `review_of`
  (the plugin's own `reviews.json`, no gh call) once per visit (asked again at an update at least 30 s after a failure, so within about a minute; its "not found",
  from a daemon still running an older plugin, doesn't mark the plugin missing): a `#N` button in the header slot opens the PR, and
  while Claude is idle (`accepts_input`) Post review / Merge above the message box open the PR pane scrolled to that
  box. They only open the pane: posting and merging still go through its confirms.
* **Merge.** Only the methods the repository allows; the default is the last one used on that repository
  (`prefs.json`). `gh pr merge --match-head-commit <the commit shown>`: if the PR moved, GitHub refuses. The confirm
  dialog warns about a draft, failing or running checks, a missing approval, conflicts — it doesn't block: branch
  protection is GitHub's to enforce. *Delete branch* starts at the repository's own setting and only deletes the remote
  branch (gh runs outside any checkout). *Merge when ready* is `--auto`, offered while checks run. After a merge (not
  `--auto`): the user's clone's base branch is fast-forwarded — `git fetch REMOTE base:base` when it isn't checked out
  (git refuses anything but a fast-forward), `git pull --ff-only` in the worktree that has it out only when that tree
  has no uncommitted changes and no session working there is in any state but idle/error/exited (an unknown state
  counts as busy). Anything else leaves it, and says why.
* **Links.** `#123` in Claude's replies (in a session whose folder is a GitHub clone) becomes a link to that PR, after
  one GraphQL query for the numbers in a message (owner and name passed as variables) says which are PRs. Code spans aren't
  searched, and a number starting with 0 or right after a colour word ("background #333") is taken for a colour code.
  github.com PR links open the PR here (Ctrl/⌘/Shift-click still opens GitHub).
* Without gh, or logged out, the routes say so (and how to fix it); without the plugin, ⋯ → GitHub says so.

**Issues.** One small change, in a session and a git worktree of its own, merged back in one tap (`grovylib/issues.py`,
the `Issues` part of `Store`; the page side is the built-in extension `extensions/issues.js`).
* On the home screen an issue's session shows indented (a left-border guide), right below its root project's own
  session, keeping each session's sorted order (`orderSessions` in `index.html`, matching a session's `cwd` against the
  `root` each issue's summary now carries). Several issues of one project stack under it; an issue whose root project
  has no session of its own falls to the end, still indented.
* **Pinning a session** (⋯ → *Pin session*, *Unpin session* once pinned) floats it to the top of the list, marked
  with a small pin glyph (a muted stroked icon, in keeping with the other header icons rather than a colour emoji). A project and its indented issues move as one block keeping their order, so pinning any session in a block
  raises the whole block (pin a nested issue and its project comes up with it). Pins are grovyd's, the same on every
  device and for the CLI: the menu item is a binding to `session.set {session, pinned}`, each listed session carries
  `pinned`, and grovyd keeps them in `$STATE/pins.json` (a list of names). At 200 a new pin is refused (`conflict`),
  never made by dropping another. A rename moves a pin and *Remove from list* (`session.remove`) drops it, both inside
  the daemon; so does reconcile when a session is forgotten behind its back (`grovy forget`), and at start-up and each
  reconcile pins follow renames made while grovyd was down (old name → its alias's session) and go with sessions that
  no longer exist (`_tidy_pins`). Another machine's session (`pc:NAME`) is pinned on this daemon, where it is listed
  (the hub sets `pinned` on its peers' sessions in `/api/sessions`), and only one that machine lists; a name already
  pinned is always accepted, so a pin whose machine has gone can still be unpinned. Its pins go when that machine is
  no longer in peers.json (only when the file was read without problems). When the hub forwards a rename of such a
  session it moves the pin itself (`peers.py` → `Store.move_pin`: the peer's list, refreshed later, doesn't know the
  new name yet); removing one goes through the peer, and the page then unpins it. The page knows those pins
  from the last list it fetched and from each `session.set` answer; opening such a session on its own fetches the list
  (`loadPins`), so its ⋯ menu says Pin or Unpin rightly. Before, pins were kept per browser in
  `localStorage` (`grovy-pins:sessions`): at start-up the page hands those to grovyd once (`session.set` for each)
  and removes the key, but only when grovyd has `session.set` (a page newer than its daemon keeps them for the next
  load, and shows them meanwhile: a session list with no `pinned` in it is an older grovyd's, so the old key's pins
  are drawn; Pin there says to restart grovy). Only a pin that is definitely gone is dropped (this machine's grovyd
  answers `not_found`); one refused otherwise, another machine's whatever its hub says (its `not_found` only means
  that machine is offline or not listing it right now), and every name not yet tried when grovyd stopped answering
  stay in the key for the next load; a name refused 5 times (counted per name in `grovy-pins:tries`; an unreachable
  grovyd doesn't count) is dropped, so a machine gone for good isn't retried on every load.
* ＋ → New issue (home screen), or the `Alt+N` shortcut (`grovy.menu`'s `key`, so it's listed under *Settings → Keyboard
  shortcuts → From extensions*), lists the trusted projects that are git repositories (a main checkout, not a linked
  worktree), each with its default branch: origin's HEAD if it has one locally, else `main`, else `master`. Always that
  branch, whatever is checked out: an issue is a fix for the main line. The list is the same `grovy.picker` as New
  session's folders (search box plus a Recent ⇄ A–Z sort, Recent being each project's `project_mtime`), so a long
  project list stays usable; it's hidden when there's only one project. Claude Code's own `--worktree` isn't used: it
  branches from `origin`'s copy, which may be behind your local branch.
* Starting one: the session's name is `issue-` plus the first words of the text (`-2`, `-3`... when taken; also never a
  branch or folder that exists), the branch has the same name, and the worktree is `<repo>/.claude/worktrees/<name>`.
  Being inside the trusted repo, Claude starts there without its trust dialog (verified with Claude Code 2.1.327).
  `/.claude/worktrees/` is added to the repo's `.git/info/exclude` (local, never committed) so `git status` in your
  checkout stays clean. The issue is saved (`$STATE/issues.json`) before Claude starts, so its SessionStart hook can
  tell Claude: make the change, test it, commit it on this branch, don't merge, push or switch branches. The text is
  then queued as the first message, typed once Claude is idle, like any other (a text starting with `/` or `!` is
  refused before anything is made: Claude Code would take it as a command). If the session can't start, the
  worktree and branch are removed again.
* The New issue form is two steps on a phone, so neither screen overflows (the project picker and the text box on one
  sheet, with the on-screen keyboard eating half the viewport, pushed Start far below the fold): first pick the
  project (a **Next** button), then describe the issue (the text box, the Ask toggle and **Start**). On the issue step
  the chosen project rides along as a back pill (`‹ <name>`) inlined with the title to save a row; it names the pick
  and taps back to change it; the `grovy.picker` keeps its own selection, so stepping back shows it still highlighted.
  A wide screen (a PC, `min-width: 1000px` — the sidebar breakpoint) has room for both, so there it's a single sheet:
  the picker (its list scrolls at 38vh), the text box, the Ask toggle and Start together, with no Next and no back
  pill. With only one project there's nothing to pick either way, so the issue step opens straight away on both.
  Driven by `TestIssuesExtension` in node on a fake DOM.
* The New issue text box is the message box's own component (`grovy.promptBox`, see "Markdown as you type"): the same
  formatting, the ✕ clear, the 📎 attachments, and Ctrl/Cmd+Enter to start the issue (as it sends a message). Files
  are attached before the session exists, so they can't key by it: `POST /api/issues/attachments`
  (`Store.save_issue_attachment`) stages each in a bucket of its own in the shared attachments folder and returns its
  absolute path; the first message names them as `Attached: <path>` lines (`box.outgoingText()`), which the new
  session's Claude reads like any attachment. Hub only (no peer proxy), pruned by the same attachment TTL.
* ⋯ → Finish issue (shown only in an issue's session, `grovy.menu(..., {when})`) shows the commits and merges them:
  **a fast-forward done by grovy**, never by Claude, so nothing lands on the base branch without your tap. The page
  sends the commit the sheet showed (`tip`), and only that is merged: if Claude committed again since, it's refused
  and you look again. Refused,
  changing nothing, while Claude is working or a request is pending, with uncommitted changes in the worktree, with no
  commits (the sheet then offers to ask Claude to commit, as a draft you send), or when the base branch moved on. In
  that last case the sheet offers **Rebase onto `<base>`**, a rebase of the issue's branch onto the base **done by
  grovy** in the worktree (`issues.rebase` → `git rebase`, `POST /api/issues/<name>/rebase` → `Issues.rebase_issue`;
  refused, changing nothing, the same way Finish is — while Claude works, with uncommitted changes, or once the base
  hasn't moved). On a clean rebase the sheet reopens caught up, with the Merge button; a rebase that hits a conflict is
  aborted (`git rebase --abort`, which puts the worktree back) and the sheet falls back to offering **Ask Claude to
  rebase** as a draft you send, since only a conflict needs an agent. A rebase that never starts (say the base ref
  vanished in a race) leaves the worktree untouched and reports that rather than blaming a conflict, still routing you
  to Claude. Where the base branch is checked out (your main checkout,
  usually), the merge is `git merge --ff-only` there, which
  updates those files and refuses if your own uncommitted changes are in the way; where it isn't, `git update-ref`
  moves it, only from the commit it was checked against. Then the session is stopped and forgotten, and the worktree
  (`git worktree remove`, which refuses if anything changed since) and the branch (once checked to be in the base branch: `git branch -d` would check the branch your checkout has out) deleted.
  Nothing is pushed.
* A **Review + Finish issue** bar sits just above the message box (the `composer` slot) in an issue's session, but only
  while Claude is idle and accepting input *and* its last answer reads as wrapped up — a deliberately rough grep of
  `s.activity` (the first ~200 chars of the last `Stop` message that `Store._set` keeps) for `done`/`finish`/`merg`/
  `complete`/`ready` (`DONE_RE` in `issues.js`). It's a shortcut only, so a false positive or a miss costs nothing.
  **Finish issue** opens the very same finish sheet the ⋯ menu does; **Review** drafts an adversarial-review prompt
  (naming the base branch, asking for a subagent review of the diff) into the message box for you to send — it never
  sends on its own. On a route change, or any update that no longer meets the test, the bar hides. Covered by
  `TestIssuesExtension`.
* **Worktrees** (the built-in extension `extensions/worktrees.js` and plugin `plugins/worktrees.py`; both off with the
  extension). Git worktrees as places to start a session in, apart from Issues (which keeps making its own, always under
  `<repo>/.claude/worktrees/`; its worktrees simply appear in these lists, marked *issue*). Also the commands
  `worktrees.list`, `worktrees.new` and `worktrees.remove` (yours alone).
  * *Trust.* A linked worktree of a trusted repo is trusted without an entry of its own (verified, Claude Code 2.1.332:
    it starts with no dialog and writes none), so `projects.folder_trusted` and `trusted_projects` accept it
    (`_main_repo` reads its `.git` file; `_linked_worktrees` lists them from `<repo>/.git/worktrees/*/gitdir`, so ones
    anywhere on disk are found, a relative backlink resolved against its entry). A `.git` file is believed only if the
    admin directory it names exists and its `gitdir` points back at that very folder (a forged `gitdir:` line in any
    folder would otherwise borrow a trusted repo's name, and Claude would still show its dialog there). `.git` is read
    only if it is a regular file (`_first_line`): a FIFO of that name must not block the daemon. `/api/projects?main=1`,
    which a page asks for when an extension's folder step is registered (and never for a peer's list), leaves out a linked
    worktree whose main checkout is listed too (`projects.main_of_worktree`), so one trusted on its own stays reachable; without it the list is complete. Starting a session in a worktree
    works either way, because the path is checked against `trusted_projects`.
  * *New session.* After a folder is picked, `grovy.newSessionStep` (index.html `folderStep`) lets the extension show a
    step instead: the main checkout (default), each existing worktree (`git worktree list`, so any location), *＋ New
    worktree…* and *Remove a worktree…*. Choosing a place continues into the usual screen for that path (its own
    conversations, Continue/Fork, Start). A place with a running grovy session offers *Open session X* and *Start another
    here*. Skipped for a peer's folders, and when the folder isn't a main checkout of a git repo (list fails: start as
    before).
  * *New worktree.* A name (the folder name and the branch) and a base branch (default branch first). A branch of that
    name that exists is checked out instead (git refuses if another worktree has it). The folder comes from
    `~/.config/grovy/worktrees.json` (`path`, and `repos` for per-repository overrides; `{repo}`, `{repo_path}`,
    `{name}`; default `{repo_path}/.claude/worktrees/{name}`, which is added to `.git/info/exclude`, as are other
    in-repo places), read at every create (no restart); a bad file or an unknown placeholder is an error shown in the
    sheet, and nothing is made. Also refused, before anything is made: an in-repo place reached through a folder the
    repo tracks as a link (`.claude -> /elsewhere` would let the repo choose where its checkout lands), and a place
    under `$TMPDIR` (unless the repo is there too) or the home folder itself, which `trusted_projects` never offers. Then `.worktreeinclude` (gitignore syntax) is applied: the files it matches that git
    also ignores (`git ls-files --others --ignored --exclude-from`, intersected with `git check-ignore`) are copied in,
    never over a file already there (`ls-files --exclude-from` lists what the file matches, intersected with
    `--exclude-standard`). Nothing is written through a link: each folder on the way is made one by one and a link
    among them skips the file (`_make_parents`; a tracked `conf -> /elsewhere` must not take a copy out), links that
    leave the repo are skipped and an absolute one into the main checkout is rewritten to the worktree. No preview and
    no size cap, but a time cap (`CREATE_SECONDS`, 25s counted from the start of the request, `git worktree add`
    included; then the rest is reported as not copied, as routes get 30s; one file being copied isn't cut short); a copy
    that fails is reported, and the worktree stays. Every `git` here (`git()`) is hardened as `plugins/git.py` is: no
    `GIT_*`, no optional locks, `core.fsmonitor` off, its own process group killed at the deadline; `dirty()` also
    refuses to run `git status` in a repo whose own config defines a filter.
  * *Removing.* `check` lists what is at risk (`risks`): uncommitted files (`git status`; `"unknown"` when git fails or
    the repo has its own filter: unknown is never clean), ignored files and folders, which removal deletes too (`ignored`,
    `ls-files --directory` so a wholly ignored `node_modules/` counts once; minus the untouched copies of
    `.worktreeinclude`'s files, a copied folder being walked for what changed in it; also `"unknown"` on failure),
    checked-out submodules (`submodules`: `git status` skips them, so their own uncommitted work isn't counted and
    `--force` deletes it), commits that are on no branch of the main line and no remote (`unmerged`; on a detached HEAD
    `detached`: the commits no branch and no remote keeps; none on a branch with no commit yet), and sessions
    running there (by their current folder or the one they started in). The sheet shows them; a tap on *Remove* is the
    consent, for that one removal only: it stops the sessions (`kill`), then sends back the very `risks` it showed as
    `confirm`, with `seen`: a hash of HEAD and the exact uncommitted and ignored paths. The plugin re-reads them and
    refuses (409, with the new ones) unless both are equal (another file in place of the one shown is not consented to), then removes with
    `git worktree remove --force` if there were any, plain otherwise. It also refuses while a session runs there, and
    for a worktree an issue made (Issues' Discard removes those; the sessions' `issue.worktree` says which), and for a
    locked one (`git worktree unlock` first: grovy never passes the double `--force` git wants for it). With sessions
    to stop, the sheet checks again first, so a removal refused for changed risks doesn't cost them. The branch is deleted only if ticked, never the default branch, and only with
    `git branch -d`: unmerged commits stay on it.
  * *Session list.* Each session summary carries `repo` (`{root: the main checkout, wt, name}` from `projects.repo_of`,
    cached 5s; peers' copies are validated in `peers.rewrite_summary`). `summary()` runs under the lock and only reads that
    cache (`repo_of(cwd, cached=True)`); `Store._warm_repos` fills it first, outside the lock, so a hung mount can't
    freeze the daemon; on one worker thread waited for at most `WARM_WAIT` (0.5s), so a session on a hung mount
    leaves that thread stuck (no second is started meanwhile) and the list answers with what is cached. The plugin `Api.sessions()`/`session()` warm it before taking the lock and pass `warm=False`. Sessions also carry `start_cwd`, where they were started. `grovy.sessionGroup` (index.html `groupOf`,
    `orderSessions`) lets the extension put a repository's sessions in one block (the first at top level, the rest
    indented, a pin raising the block): a worktree's session is tagged `⎇ NAME` after the repository's name, a main
    checkout `⎇ main` only when the repo has other sessions. Sessions with no `repo` keep the Issues nesting.
  * *Limits.* Local sessions only (a peer's sessions are grouped by their own `repo`, but peers' worktrees can't be
    listed, created or removed). Removing a worktree is by name from a list; creating and removing aren't in the
    session ⋯ menu. A worktree whose folder was deleted by hand (`git worktree prune` pending) is left out of the lists.
* **Report** (the built-in extension `extensions/report.js`, for bootstrapping grovy on itself) files an issue in
  grovy's *own* repo straight from a picture of the screen. `Alt+R`, or a two-finger press-and-hold anywhere (~0.55s; a
  finger moving over 12px, lifting, or the browser cancelling the touch drops it: fingers always jitter a little), opens a
  paint overlay *on top of* the current page — a canvas plus a top action bar and a bottom note panel, appended to the
  body at a very high `z-index`. While it is open the page is shrunk into the space between the bars (each other
  child of `<body>` gets the same translate+scale about the viewport's corner, so fixed sheets shrink too; refitted when
  the window or a bar resizes); strokes are kept in page coordinates, and the page is unshrunk while sampling, so the
  elements and rects the agent gets are the real ones. It is deliberately non-destructive: it never changes the route or closes a sheet, so
  the page stays live underneath and cancelling (✕ or Esc) drops you back exactly where you were. You paint over the
  region(s) you dislike (it can span several elements); on filing, the overlay hides itself and samples points along
  the strokes with `document.elementFromPoint`, collecting the distinct on-screen elements under the paint (tag, id,
  classes, label/text, bounding rect) — so the user points visually and never sees the DOM. The note, that captured
  context, where the user is (route, the open session with its state and folder, an open sheet/viewer/error banner,
  scroll position, focus, layout and browser, viewport, theme) and grovy's repo and commit become the agent's first
  message, with the path of a **screenshot**: when the overlay opens (before the keyboard squeezes the page) the live
  DOM is cloned with what a clone loses written back in (form values, canvases and same-origin images as data URLs,
  inner scroll offsets as transforms, fixed and stuck elements pinned where they are on screen, and CSS animations and
  transitions frozen to their settled end state — else the `<foreignObject>` restarts every entrance animation at its
  0% keyframe and a just-opened sheet is captured invisible, at `opacity:0`, over an undimmed page), and on filing it is
  drawn as an SVG `<foreignObject>` into a canvas, the paint on top, and sent as a PNG to `POST /api/report/screenshot`
  (`Attachments.save_report_shot`: PNG only, into the attachments folder's `.report`, which every session may read and
  no session can be named). No library; external fonts and CSS `url()` images other than `data:` ones don't show, and
  where the browser refuses to draw it (an older Safari taints the canvas) the report goes without, and says so.
  `POST /api/report` → `Issues.report_grovy_issue`, which resolves grovy's own main checkout (`issues.grovy_repo`,
  from `core.HERE`, de-worktree'd via `--git-common-dir`) and files it with the ordinary `create_issue` path. On a
  graft it is refused with a clear message (filing on the trunk's grovy from a graft isn't wired up yet, so it never
  quietly files on the graft's own copy — the one that isn't merged or deployed). In the conversation the phone renders
  that first message as a message, not a wall of text: `reportParts`/`reportNode` (`index.html`) split it on the
  `--- Filed from the grovy phone UI…` header, show the user's note and the screenshot inline (the `.report` folder is
  served as a thumbnail like any attachment — `read_attachment` allows that one fixed, non-session name), and tuck the
  captured context behind a *"Context sent to the agent"* toggle (still sent to Claude verbatim, just collapsed).
  `reportParts` also reads the captured `Viewport: W×H` line and `attNode(shot, shape)` stamps it on the `<img>` as
  `width`/`height` (CSS keeps them `auto` so they only fix the aspect ratio), so the screenshot's box is reserved
  before the pixels load: the bubble doesn't grow when the image arrives — a reflow that would slide a Report paint
  stroke (anchored in page coordinates) off what it pointed at. Note the daemon only serves `.report` once restarted
  after this landed (it's a `grovylib` change), so on a daemon older than the commit the thumbnail 404s to a chip.

**New projects.** ＋ → New project (home screen) makes a project and starts a session in it (`grovylib/newproject.py`,
the `NewProjects` part of `Store`; the page side is `extensions/projects.js`).
* Always in the projects folder, `GROVY_PROJECTS_DIR` (default `~/dev`): `<dir>/<name>`, made only if nothing is there.
  Names: letters, digits, `.`, `-`, `_`, starting with a letter or digit (max 64). The session is named after the
  folder (other characters become `-`; `-2`, `-3`... when taken).
* Blank: `mkdir` + `git init`. From a remote: `git clone -- URL`, only `https://` (no user or password in it), `ssh://`
  or `user@host:path`, and only over https or ssh (`protocol.allow=never` with those two allowed: no `ext::`, which
  runs a command, nor `file`; no submodules; a host always starts with a letter or digit). git never asks anything:
  no credential prompt, and it runs in a new process session with no terminal, so ssh can't ask about a host key and a
  repo you have no access to fails at once. After 5 minutes the whole process group is killed (git's helpers too).
  Git LFS fetches nothing (`GIT_LFS_SKIP_SMUDGE`: the repo's `.lfsconfig` would choose where from). A failed one
  leaves nothing. The clone runs outside `project_lock`, its folder reserved in `fresh` meanwhile.
* **Workspace trust.** A new git repository is its own trust boundary, so Claude asks whether to trust it and holds
  back every hook until it's answered. grovy answers it for you: blank projects at once (grovy just made them, empty);
  a clone only after the phone has shown what Claude would load from it once trusted, and you tapped Trust (the
  request must say `trust: true`). The list (`newproject.review`): `.mcp.json` and every `settings*.json` under a
  `.claude/` first, with the commands they name (hooks, MCP servers, status line, key helpers, env, plugins and
  marketplaces; 6 per file, then "… and N more"); then the rest of each `.claude/` and every `CLAUDE.md` (up to 4
  folders deep). A symlink within the clone is reviewed as what it points to (a symlinked `.claude` is walked); one
  leading out of it is flagged with the ones that run commands. At most 40 lines, then "… and N more". A settings
  file that can't be read (over 1 MB, not JSON, nested too deep) says so and to not trust it unless you know it;
  a review that fails altogether says the same, never stranding the clone. Each made project gets a random token that only the page that made it holds:
  starting or deleting it needs it, so if another tab makes the same name again (which deletes the first, left
  behind), the first tab's Trust is refused rather than trusting a clone it never saw. Closing that sheet, Delete
  the clone, or a failed start after the sheet closed deletes the folder (only one grovy made and that never got a
  session: `fresh`, in memory). Answering: the session is started as any other, then `newproject.accept_trust`
  reads the visible screen (`capture-pane` without scrollback, the only screen reading grovy does) and presses Down
  only while "No, exit" is the one highlighted line of that question, and Enter only while "Yes, I trust this
  folder" is (wording verified with Claude Code 2.1.328, whose default is No); a key that changed nothing in 2s is
  pressed again, 3 times at most, and only while the screen is exactly as it was when it was pressed (Claude's
  dialogs drop keys for a moment after they open; a slow answer must not get a second Enter that lands on the next
  dialog). It is done when `~/.claude.json` says the
  folder is trusted: Claude writes that itself, grovy never does. Anything else on the screen and it stops, after
  20s, having pressed nothing else: the session opens with a note to answer in the terminal, and the first message
  is not queued (it is put in the message box).
* If starting fails after the tmux session was made (a tmux timeout), it counts as started: the folder is never
  deleted from under a Claude that may be running in it.
* The first message is optional, and queued like an issue's (a `/` or `!` start is refused before anything is made).
* Discard stops the session and deletes the worktree and branch with their commits and changes (`--force`, `-D`),
  after you confirm. Finish and Discard leave both alone while another live session works in the worktree (one
  started there from ＋, now or at its start: it is a trusted place) and say so. An issue's session can't be removed from the list (⋯ → Remove): that would leave its worktree
  and branch with no way to finish or discard them. What a cleanup couldn't do (stop the session, remove the worktree
  or branch) is said, never hidden.
* git runs with argument arrays, a 60s deadline and no credential prompt, in your own trusted repository: its hooks
  (post-checkout, post-merge) run as they would for you. Issue actions take `issue_lock` (one at a time) and run git
  outside `Store.lock`. Renaming an issue's session keeps the issue (the branch keeps its name).

**Desktop.** At 1000px wide or more there is no home page: the session list is a sidebar beside every route, built
by the same `listNodes()`/`sessCard()` as the phone's home screen (worktree nesting, peer warnings, pages), made
compact by CSS, refreshed on any session's event at most every 400ms and only fetched while it's shown. `#/` shows
"Pick a session" on the right. Sheets (menus, dialogs) are centred dialogs there, with a ✕ (`#sclose`), rows that
highlight on hover, and their body scrolling under the ✕; the phone keeps the bottom sheet. The sidebar header has the
same ＋ (New…) and ⋯ (settings) as the phone's home screen. There is no header row: the pill and the session's ⋯ float at the top right
(over the margin beside the conversation; on a window just over 1000px they can overlap a message's corner). The grove
backdrop stays, fainter, behind every route. Right-click (a mouse only: the event's `pointerType`, or `pointer: fine`
when it has none) does what ⋯ menus and an item's own small buttons do on the phone (`#ctx`). Any node can carry items
(`h(..., {ctx: el => [...]})`; extensions: `grovy.contextMenu(node, items)`); the menu lists the nearest one's, then
each enclosing one's below a divider (a code block's Copy code, then its reply's Copy, Quote, Show tool calls). Items
that mirror a button go through `press(button)`, which clicks that button, so its checks hold (Allow on a card too large
to show stays disabled), and on a permission card the first, focused item is a Copy, so Enter in the menu never
approves. Carriers: session cards (Open, Pin/Unpin, Rename, Update, Resume, Stop, Remove), page cards (Open, new tab, its session,
Delete), replies, your messages (Copy, Quote; Cancel while queued), subagent reports, code blocks, attachments, tool
lines in "Worked for", permission cards (Copy, Deny, Allow once), folders in New session (Start here, Copy path). The
conversation's background gives the open session's ⋯ items, the rest of the sidebar or an empty right side grovy's.
With text selected in a message (`selectedText()`, what the phone's Quote button takes), it offers Quote selection and
Copy; the docked Quote bar is then hidden (wide screen with a mouse), and letting go of a mouse selection in a
message shows a small bar with ❝ Quote and Copy right above it (`#selbar`; gone when the selection is, on scroll or resize). Text boxes, a selection anywhere else, links and pictures inside a message, and Shift+right-click keep the
browser's menu. Extensions' ⋯ items appear only for the open session: they act on `grovy.session`. Remove/Delete
buttons are hidden in the sidebar (they are in the menu). ↑/↓ move in it, Esc or Tab closes it. A page opened from the sidebar may belong to another session: the viewer looks pages up in both lists
(`pageOf`), so the conversation's refresh doesn't close it. Keyboard:
Ctrl/Cmd+Enter sends (Enter stays a new line, as on the phone); typing with nothing focused goes to the message box;
Alt+↑/↓ switch to the previous/next session (not from a full-screen message box); Esc closes a sheet or the page viewer, else the `/` picker, else shrinks a full-screen message box, else leaves
the box. In the `/` picker the first command is highlighted; ↑/↓ move, Tab or Enter completes. Sheets take focus, keep Tab inside, and give it back
when closed. With a mouse (`pointer: fine`), opening a session focuses the message box; never on a touch screen (it would
pop the keyboard), and permission cards are never focused automatically, so a stray Enter can't answer one. Live
re-renders keep keyboard focus on the same control (`paint()`, matching rebuilt rows by `data-fk`).

**Voice mode.** `extensions/voice.js`, ⋯ → Voice mode in a session (its menu item runs inside the tap, which is
where iPhone allows the microphone, speech and sound to start). A loop of listen → send → wait → read the reply →
listen, in one session at a time (opening another ends it), shown in a bar in the composer slot with Send / Skip /
Talk / Pause / End buttons. It uses the browser's Web Speech API only: `SpeechRecognition` (continuous, interim
results; on Chrome the audio goes to Google, on Safari to Apple) and `speechSynthesis`, so it needs a secure context.
* **Sending** is the word "send" (or "send it") at the end of what was said, then 1.2s with no more speech (interim
  results restart the wait): a final result in that time takes it back, so a "send" mid-sentence becomes part of
  the message. Anything else that stops listening in that time (a reply, a request, a pause) leaves the message
  unsent, without the "send". Each final result is used once, and on Chrome for Android, which repeats the earlier
  finals at the start of each new one, only the new words are added. It goes through `grovy.send`,
  so send hooks apply. Spoken commands, said on their own: "more", "repeat", "scratch that", "voice off".
* **Replies** are the `Stop`/`StopFailure` events newer than the newest event the page had seen when voice mode was
  turned on (so nothing older is read). One that comes while paused is held, not read, and the mic stays off: Talk
  ("Talk (hear the reply)") reads it, then listens. The markdown is turned into speech: code, tables, widgets and display math
  are named ("There's code on screen"), links become their text, URLs their host, paths their file name,
  `file:line` "file line N", commit hashes "a commit". Only the first 20,000 characters are read, and every pattern
  is bounded, so hostile text can't make it slow (tested on 100KB inputs). Long replies are read in portions of
  ~450 characters ("more" reads on), as utterances of at most ~200 characters (some browsers stall on long ones).
  Only the current utterance's end moves on; one whose end never comes is cancelled after a timeout, so the mic is
  never started while something is still being said.
* **While Claude works** nothing listens (it would hear the speech); a few words about the current tool ("Running a
  command") at most every 12s, starting 6s after sending. Talk listens anyway (a message then steers). Claude ready
  with nothing queued 4s after sending means no reply is coming (a failed message, or a command that gives none):
  it listens again.
* **Requests are read out but never answered by voice**: a permission (the tool, a Bash command's description, an
  edited file's name) or a question with its options, then "Tap ... on screen". A misheard "yes" must not approve
  anything. A request that arrives while a reply is being read waits until it's done.
* **Pauses** (until Talk is tapped): recognition blocked (`not-allowed`, `service-not-allowed`: with the settings to
  check), ending within 1.5s three times in a row, the page hidden, or the session going `exited`, `error`,
  `unknown` or to a terminal dialog (said aloud). Recognition that ends after a silence is restarted. A wake lock
  keeps the screen on while voice mode is on.
* **Limitations.** Only with grovy open on screen (a locked or backgrounded phone stops the browser's mic and
  speech). Restarting recognition after speaking happens outside a tap; a browser that refuses that pauses, and
  Talk resumes it. On iPhone, recognition needs Dictation turned on, and after recognition speech can come out
  quieter. On Android, each restart of recognition (after every silence) may play the system's beep. An Esc in the
  terminal sends no hook, so voice mode keeps waiting until Talk. Firefox has no speech recognition. Technical
  words and names are often misheard.

**Math.** Markdown rendering (`md()`/`inline()` in `index.html`, so replies and anything else drawn with `grovy.md`,
such as commit messages) finds LaTeX: `$…$` and `\(…\)` inside a line, `$$…$$` and `\[…\]` either inside a line or
on lines of their own (a block, up to 60 lines, ending at a blank line; one punctuation mark after the closing `$$` is
kept). Display math is centred and scrolls sideways when wide; inline math doesn't wrap. A `$…$` needs no space after
the opening `$`, none before the closing one, and no letter, digit, `$`, `(` or `{` right after it, so `$5 and $10`,
`$PATH:$HOME` and `$(pwd)/$(ls)` stay text; a code span that starts first wins. Math is matched last in the inline pattern, so it only wins where it starts first (`$a_1 * b_2$` is not italics, while
`**$x$**` is bold math). Drawing is the built-in extension `extensions/math.js` (`grovy.math`): a small TeX parser that
builds MathML node by node, which the browser lays out itself (MathML Core: Chrome 109+, Safari, Firefox), so no
library, font or CSP change. It covers what replies hold (fractions, roots, scripts and primes, Greek, operators,
relations and arrows, big operators with limits under them in display only, functions, accents, `\mathbb`-style fonts
through the Unicode math letters, `\text`, `\left…\right`, `\big`, matrices, cases, `aligned`, colours). An unknown
command shows in red and the rest still draws; TeX it can't read (unbalanced braces, a missing argument, `\left`
without `\right`, over 4000 characters, nesting over 40 deep, `\rm`/`\color` scopes included) shows as written in a
code span, with the reason as its tooltip, and so does all math when the extension is off. The TeX is untrusted: the
only values taken from it into attributes are a colour matching `#rgb`, `#rrggbb` or a plain name, and `\hspace`-style
lengths as numbers clamped to -2..10em. `\text{…}` keeps its words: spacing commands become spaces, other commands
are dropped. A sign right after an operator or at the start is unary
(`= -2`); plain `(`, `|` get no spacing, as in TeX. Claude reads the delimiters in `grovy help widget`. Not done:
macros (`\newcommand`), `\tag` numbering, line breaking of long inline math, display math inside list items, and
a `|` inside math in a table row (it splits the cell: Claude can write `\vert`). False positives remain possible
for `\(…\)`/`\[…\]` in prose about regexes.

**Widgets.** Claude's reply can contain ` ```widget ` blocks holding one JSON object: `chart` (bar, line, pie),
`stats`, `progress`, `note`, `log`, `checklist`, `choices`, `form`, `diagram`, `image` or `file`. The page draws them itself with DOM and SVG
(the renderers are the built-in extension `extensions/widgets.js`, one `grovy.widget` per type: `custom.js` can replace one,
or turn them all off with `grovy.disable("widgets")`, after which every block shows as not shown);
nothing from Claude is run or parsed as HTML. Invalid JSON, an unknown type or a block its schema refuses shows
"Widget not shown: <reason>" followed by the raw block, on the phone only (handing the error back to Claude would be
a decision made for the user). `choices` and `form` only fill your message box (asking first if it already holds a draft);
you send it like any message. The terminal shows the raw JSON, so `grovy help widget` says to keep the key facts in plain text too.
* **A schema registry** (`grovylib/widgets.py`). Each type is declared once as data: `name`, a one-line `doc`, a JSON
  Schema in grovy's subset (`grovylib/schema.py`, minus `$ref` and `fn`: the page checks it alone) and an `example`.
  grovy's are `extensions/widgets.json`; the user's are `~/.config/grovy/widgets/*.json` (one declaration, or
  `{"widgets": [...]}`; up to 100 files of 256 KB), and one of the user's replaces grovy's type of the same name. Every
  schema gets the frame's fields: `type` (the name, required) and `tone` (ok, warn, bad). A file is checked when
  loaded (`check_schema`, a one-line doc, the example valid against the schema): a bad one is left out and reported
  (`widget.list`, `grovy help widget`, the daemon's log at start), never fatal, whatever is wrong with it (any
  exception, per file and per declaration). It is read without blocking (a FIFO is "not a regular file"), at most
  256 KB, and refused past 40 levels of nesting, counted before parsing (`json.loads` recurses per level: 100k
  brackets would otherwise raise RecursionError in the daemon's start and every page load). Loading is cached until a file
  changes (mtime, size, inode, and the folder's listing).
* **Commands** `widget.list` (types, where each is from, and the files not loaded, with why) and `widget.get {name}`
  (doc, schema, example), read-only; `grovy widget list`, `grovy help widget [TYPE]` (fields, defaults, sizes and the
  example as a block; `--json` for the schema; read from the files when grovyd is down).
* **The page checks each block before its renderer.** `load_index()` puts `{schemas: {type: schema}, user: [types the
  user's files declare]}` in a `grovy-widgets` meta tag (the page reloads when a widget file changes, like
  extensions). `widgetNode` checks the spec with `wcheck` and the renderer gets the checked copy, defaults filled in.
  `wcheck` strict is `schema.validate` for the subset, with the same verdicts (a test runs both on the same cases:
  lengths in code points, 1.0 an integer on both sides (`validate` turns it into 1), enum/const compared as canonical
  JSON, only own keys: a `"__proto__"` key is an ordinary field, never the result's prototype, and `constructor`
  never finds a renderer). **Blocks are drawn leniently**, as the renderers before the schemas read them, because old
  replies are drawn again on every load and scripts' `grovy.show` predate the schemas: unknown fields are dropped,
  numbers given as text read as numbers, `"true"`/`"false"` (any case) and otherwise the old renderers' truthiness as
  booleans (`"multi": 1` is still a multi-select), scalars as text; an optional value that doesn't fit is dropped (its
  default applies) after matching the enum in any case and mapping known synonyms (`in_progress`→running,
  `pending`/`blocked`→todo, `cancelled`→skipped, `error`→failed or bad, `LR`→right, `TB`/`TD`→down, `good`→ok,
  `checkbox`→toggle, `radio`→select, `info`/`neutral`→none, ...); a missing or null required *scalar* is left to the
  renderer; text over `maxLength` and lists over `maxItems` are cut. Refused, with its path, is what can't be drawn
  right: not an object, a list or object missing or of the wrong kind, a list too short, a list item that doesn't fit
  (`series[0].values[0]: expected number, got string "x"`), a required field given as something it can't be read as
  (a note whose text is a list), and a number that is there but can't be read, even an optional one (`max: "10
  files"` would otherwise draw 3 of 100). A test draws ~70 variations that drew before the registry. **Without the
  meta tag** (a page newer than its grovyd, until it is restarted) nothing checks the block before its renderer, so
  `extensions/widgets.js` keeps a few checks of its own that change nothing on a checked spec: numbers given as text
  read, lists cut to the schema's size, an unknown chart or field kind the default, and a list or object of the wrong
  kind refused with a readable Error (`series must be a non-empty list`), never a TypeError (a test draws the same
  ~70 old variations with no schemas). The strict schemas stay what `grovy help`, the docs and the
  hint describe. Renderers keep only what a schema can't say: a series as long as its labels, a pie that adds up to
  more than 0, unique node ids (an edge naming an unknown node adds it, labelled with its id, as Graphviz does), a
  progress value that is a number, an image's `src` and a file's `url` in the shape grovy prints, a select with
  options. **Whose renderer:** grovy's schema for a type checks only grovy's own renderer (registered by the built-in
  `widgets` extension, `WIDGET_BY`); a `grovy.widget` from `custom.js` that replaces it gets the spec as it is and
  checks it itself, unless the user's `widgets/TYPE.json` declares the type, which then checks whatever draws it. A
  type with no schema is passed as it is, as before.

**Image widget.** `grovy image FILE [--caption T]` checks the file is a real png/jpg/gif/webp (extension and magic
bytes, ≤ 20 MB), copies it to `STATE/images/SESSION/DATE-TIME-RAND-NAME` (mode 600, kept like pages, never pruned)
and prints a ` ```widget ` block `{"type":"image","src":"SESSION/FILE"}` for Claude to put in its reply. The page
fetches it from `GET /api/images/SESSION/FILE` (logged in; name pattern and image types only; `O_NOFOLLOW`; served
as an image with `default-src 'none'`), so a widget can only show images grovy copied, never an arbitrary path.

**File sharing.** The built-in plugin `plugins/share.py` lets a session's Claude hand the user *any* file to download
on the phone: `grovy x share FILE [--caption T]` (the CLI `x` verb forwards to the plugin's `command`, see
"Plugins"), or the command `share.new {path, caption}` (`grovy share new FILE`), which answers the widget's JSON itself (not a block: what Claude is told, `grovy help widget`, names `grovy x share`, whose output is the block to paste). Unlike the image widget, the file is **not** copied — `grovy.download(path)` registers the file's path
and returns a `/xfile/TOKEN` URL (token = 16 random bytes), and the plugin prints a ` ```widget ` block
`{"type":"file","name":..,"size":..,"url":..}` for Claude's reply; the phone draws it as a card with a Download
button (the `file` widget in `extensions/widgets.js`). Tapping it is a top-level navigation, so the `SameSite=Lax`
login cookie goes with it. grovyd serves `GET /xfile/TOKEN` (behind the token like everything past `_authed`) by
streaming the file from disk — no size limit, not read into memory — as `Content-Disposition: attachment`,
`application/octet-stream`, nosniff, `default-src 'none'`, `X-Frame-Options: DENY`, so an arbitrary file a session
offered is always a download and can never render or run on grovy's origin. It opens the path fresh each time (a
regular file only), so a file that has since moved or been deleted is a 404, not a half-sent 200. The offer points
at a path, not a copy: the file must still be there when the user taps, and a session's own output (a report, CSV,
zip or log it just made) is the intended use. The registry is in memory and bounded (oldest dropped past 4000), so
offers don't survive a daemon restart. Because the daemon runs as the user and serves only paths a session (also the
user's own code) chose, this adds no read reach beyond what the session already had; the login is what keeps it off
the LAN. Without the plugin (`GROVY_PLUGINS=0`, or a user `share.py` that replaces it) there is no `share` verb.

**Live widgets (from scripts).** A long command Claude runs (training, a build, a batch job) can show cards in the
chat *while it runs*, between your message and Claude's reply, and update them in place. Sessions get grovy's folder
appended to `PYTHONPATH` (after any entries of your own), so a script can `import grovy`:
`grovy.track(iterable, title)` (a progress bar, like tqdm), `grovy.progress(title, total)` with `.set(n, note=)` /
`.advance()`, `grovy.note(markdown)`, `grovy.log(title)` (a file-like object showing the last lines written, ANSI
colours stripped) and `grovy.show(widget)` → `.update(widget)` for any widget type. Shell equivalents:
`cmd | grovy tail --title T` (copies stdin to stdout unchanged), `grovy progress KEY N --max M [--done|--failed MSG]`,
`grovy note TEXT`, `grovy show JSON --key K`. `grovy help live` describes them, for scripts Claude writes to run, not
for your code; in a session started before `PYTHONPATH` was set it spells out the path.
* **Never hurts the script.** Outside a grovy session every call does nothing. If the daemon can't be reached the
  library goes quiet for 30s instead of waiting on each call (1s timeout). The CLI reports problems on stderr and
  exits 0 (except for invalid JSON), so a `set -e` pipeline doesn't die because of the phone.
* **Throttled, last state guaranteed.** The library sends at most one update per widget every 0.5s; a background
  thread sends the latest state if no later call comes. Each update waits for the daemon's ack, so updates arrive in
  order. The daemon refreshes browsers at most every 0.5s per session (always including the last update).
* **Lifecycle.** A card is `running`, `done`, `failed` (with a message) or `stopped`. Used as a context manager, an
  exception marks it failed; widgets still open when the script exits are closed then: `done` for a complete bar,
  `failed` after an uncaught exception, otherwise `stopped`. A `kill -9`ed script leaves its card `running`, with the
  time of its last update shown.
* **Storage.** One `Live` event per card (socket message `live`: session, key, spec, status, message). Updates
  replace the event's data and bump `rev`. The event log gets the record again under the same id at most every 2s
  while running (the reconcile loop writes the latest), and at once on a final status. Loading keeps the last line
  per id, so history and restarts show each card once, in place. A key whose card has left the in-memory history
  starts a new card.
* **Limits.** 64 KB of JSON per widget, at most 30 new cards per session per minute (updates are unlimited), so a
  runaway loop can't push the conversation out of the history. The page validates and renders the widget, as for
  ` ```widget ` blocks; an invalid one shows "Widget not shown".

**Auto mode.** Its classifier can't know grovy is local: in auto mode, a "make me a local page" request had
`grovy page publish` blocked as *Unsanctioned Communication* (reproduced 2 of 2 times without the fix, 0 of 2 with
it). The per-session settings therefore carry an `autoMode` block (`auto_mode_hints()`): an `environment` entry
describing grovy as your own tool that only talks to your daemon over a private socket, and an `allow` entry saying
that showing work to you through grovy (page, note, progress, show, tail, the Python functions) is answering you. It
covers the grovy invocation only; anything else on the same command line is judged on its own. Both lists start with
`"$defaults"`, and grovy never sets `soft_deny`/`hard_deny`, so every built-in rule stays. Check the effective
config with `claude --settings $STATE/hooks/NAME.json auto-mode config`. `grovy help page` also says to run
`page publish` as a command of its own.

**Pages.** For anything bigger than a widget (a report, a dashboard, an interactive explorer), Claude writes an HTML
file and runs `grovy page publish FILE --title "..."` (`grovy page ls`, `grovy page rm NAME`). The session comes from
`$GROVY_SESSION`; pass `--session` elsewhere. grovy stores a **copy** (`$STATE/pages/<id>.html`, max 5 MB) and never
serves files from disk directly. Publishing the same name again creates a new version, and an open viewer reloads.
The chat shows a card; Open shows the page full-screen (the back button closes it), and ⋯ → Pages lists and deletes
them. Removing a session deletes its pages. A page is served from `/p/<id>` (token required) with a CSP sandbox:
* opaque origin, so no cookies, no `localStorage`, no grovy API, no access to the app or to other pages;
* scripts and styles only inline or from cdnjs, jsdelivr and unpkg, plus Google Fonts;
* `connect-src 'none'` and images only from `data:`/`blob:`, so no fetch, XHR, WebSocket or image beacons;
* no form submission, popups or top-level navigation.

`grovy.send(text)` in a page fills your message box, exactly like a widget; nothing is sent by itself.

**Sharing a page on the network.** In the page viewer, **Share** gives the page an
extra link, `/s/<random 128-bit token>`, that works **without the grovy token** for anyone who can reach the daemon
(so only when it listens beyond localhost, e.g. `--bind 0.0.0.0`). The link serves only that page, under the same
sandbox, without the `grovy.send` bridge, and grants nothing else. Republishing keeps the link and updates what it
shows. **Stop sharing** (`grovy page unshare NAME`) revokes it; sharing again issues a new link, and deleting the page
revokes it too. Sharing exists **only on the phone**: there is no CLI or socket command for it, so a Claude
session can publish pages but can't make one public.

## Commands

Everything grovy can do is becoming a **command**: a named, typed, documented action that every surface calls the
same way (the plan and its reasoning: [`commands.md`](commands.md)). Phases 1 and 2 are in: the registry, the
dispatcher, the transports, a first slice of commands, and who may call what (identity, grants, asks). The older
routes and CLI verbs stay; each command wraps the very `Store` method its older route calls, so the two can't drift
apart while both exist.

* **Registry** (`grovylib/registry.py`, built by `corecmds.build` into `Store.registry`). A command is `noun.verb`
  (lowercase, 2–4 dotted parts), defined once with a doc line and a JSON Schema for its arguments, plus `read`,
  `destructive`, `user_only`, CLI `positional` arguments and table `columns`. Core verbs come from a fixed list
  (`registry.VERBS`; a test checks every core command). Commands so far: `session.list/get/stop/resume/rename/set/remove`,
  `page.list/get/new/remove`, `command.list/get`, `ask.list/answer` (user-only), `stream.*`, `notification.list`,
  `rule.new/list/get/set/remove` (see "twig in grovy"), `plugin.list`, `widget.list/get` (see "Widgets"), what the
  older routes do (phase 7c, below: `prompt.*`, `permission.*`, `session.new/restart/cancel/history.get`,
  `model/theme/extension.*`, `project.*`, `issue.*`, `grovy.*`, `login.get`), and the plugins' own (below: `git.*`,
  `github.*`, ...).
* **Arguments** are one JSON object, checked by a small validator of a JSON Schema subset (`grovylib/schema.py`:
  types, enum/const, properties/required/additionalProperties, items/prefixItems, lengths, bounds, default, and only
  tagged `oneOf`; no `pattern`, no `$ref` except to domain types). `check_schema` refuses anything outside the subset
  when a command is defined. Unknown fields are refused, with the nearest name suggested. Defaults are deep-copied.
* **Domain types** (`{"$ref": "grovy:session"}`) resolve references once for every command: `grovy:session` accepts a
  name, an old name a renamed session still reports, or `self` (the calling session; invalid from the phone);
  `grovy:page` accepts an id, `SESSION/NAME`, or a bare name inside a session (and completes as `SESSION/NAME`). A
  `pc:` value of either is another machine's: the call runs there and is resolved there (see "Commands on other
  machines"); with no such machine it is `unavailable`. Each can list candidates (`/api/cmd-complete`, socket
  `complete`; for you, a session's include other machines' `pc:NAME` from the lists the hub holds, and a `pc:` prefix
  asks that machine). Completion lists names, so anyone else gets a session's or page's candidates only where its
  grants allow `session.list` / `page.list` (`peercmds.COMPLETE_AS`), a plugin type's where they allow the listing
  command it declares (`grovy.type(..., listed_by="process.list")`: taskmgr's processes, transfers, http servers;
  `peercmds.listing_for`), and other types' none from another machine (here, their own `complete(prefix, call)`
  decides: it gets the caller). `session.set` alone keeps another machine's `pc:NAME` here (`corecmds.PEER_OK`: a pin is kept on
  the daemon that lists it), for a machine in peers.json.
* **Results and errors.** A result is JSON; the frontends format it. Errors are
  `{"error": {"code", "message", "data"?}}` with `invalid` (400, exit 2), `not_found` (404, 3), `denied` (403, 4),
  `conflict` (409, 5), `unavailable` (503, 6), `failed` (500, 1). A Store method's `(status, result)` maps onto them
  (`registry.unwrap`). An exception inside a command or a domain type's resolver, or a result that isn't JSON, is
  `failed` for that call only. A command defined without arguments refuses any (a typo never passes silently).
  `invalid` carries the argument schema (and the failing part), `not_found` near names: errors that teach.
* **Surfaces for a model** (phase 7b). Sessions use the CLI and `import grovy`, told of them by the short SessionStart
  hint ("Session settings and context"); `grovy help` lists the commands by noun and ends with the topics. **`grovy
  mcp`** (`grovylib/mcp.py`) is an optional MCP server on stdin/stdout for clients that only speak MCP, off by default
  (nothing starts it but a client configured to: `claude mcp add grovy -- grovy mcp`): each command but the user-only
  ones is a tool named with `_` for `.` (`session_list`), its argument schema the input schema (a domain type is a
  string, a twig function its source), its doc the description, `read`/`destructive` as annotations. A call goes
  through the socket as `grovy call` does, so the caller and its grants are whoever runs it (inside a session, that
  session). A command's failure is a tool result with `isError` and the error as JSON. It answers the client's
  `protocolVersion` if it is one it knows (2025-06-18, 2025-03-26, 2024-11-05), else its own. Two commands whose
  names map to one tool (`a.b_c`, `a_b.c`): the first wins, the other is named on stderr. A line it can't parse
  (bad UTF-8, nesting too deep) is a parse error, and anything that goes wrong answering one is -32603: one bad line
  never ends it. Minimal on purpose: JSON-RPC lines, `initialize`, `ping`, `tools/list`, `tools/call`; no change notifications (restart it after plugins change),
  no streams, watches, resources or prompts; results are JSON text.
* **Who is calling** is decided by the credential, never by what a request says (`registry.Caller`). **The user is
  HTTP with the login cookie (or bearer token), and nothing else**: what only you may do (answering an ask) is on
  the phone. **A session's own socket** (`core.session_sock_path(NAME)`: `$STATE/s/NAME.sock`, mode 0600, or, when
  that path would pass AF_UNIX's ~100 bytes, `$XDG_RUNTIME_DIR/grovy-HASH-s`; never a guessable folder in /tmp; with
  neither, no session sockets): **that session**, whatever its messages say. The folder must be a real folder of ours
  with mode 0700 (`core.private_dir_ok`, checked by the daemon before opening sockets and by the client before using
  one); otherwise there are no session sockets (said once in the log) and everything uses the shared socket. grovyd
  opens one per registered session and per old name a renamed session still answers to (`grovyd.SessionSocks`,
  synced from sessions.json at every reconcile, rename and forget; a thread blocked in `accept()` each, woken by
  `shutdown` on close; stale ones cleared at start), and closes them when the session is forgotten (all of them when
  grovyd stops). Each takes at most 32 connections at once, the shared socket 128 (one over the cap waits for a
  slot, up to 60 s, queued in a 128-deep backlog: a hook is never dropped for load), and every connection gets 10 s to
  send its request line (only that: a PermissionRequest hook then waits as long as you take). A session started now gets `GROVY_SOCK` in its environment; `core.client_sock_path()` uses it when it is in
  this state dir's socket folder, else the socket of the `GROVY_SESSION` it runs in if one is open (sessions started
  before this, hooks included: hooks run the code on disk; so `SESSION_ENV_VERSION` wasn't bumped and they aren't
  shown as outdated), else the shared socket; a session socket that isn't open yet falls back to the shared one.
  **The shared socket is never the user**: a session's command can easily end up outside every pane with a clean
  environment (`tmux new -d`, `systemd-run --user`, cron), so nothing there proves it is you. `identity.
  main_socket_caller` looks at the calling process (`SO_PEERCRED`, read before the request; another UID is refused):
  a process whose ancestry (`/proc/PID/stat`) holds a pane of one of this daemon's grovy sessions
  (`tmuxctl.pane_owners`: every pane, every window) is that session; anything else (your terminal included) is
  `local`: a session's permissive defaults and grants.json's top-level rules, never a user-only or `NEVER` command,
  the limited `session.get` view. Its `GROVY_SESSION` is only what `self` means for it, for convenience
  (`Caller.claimed`): grants and plugins never read it, and a `self` rule never matches it. The pane list is cached
  2 s for "it is session X"; "in no pane" always takes a fresh list.
* **Hooks** are attributed the same way: on a session's socket a hook or status line event is that session's (a
  renamed session's old name counts as its own); naming another session drops it, so a session can't send events for
  another. On the shared socket, the same holds for a session found by its process. A caller that couldn't be
  identified (`local`: tmux not answering, a hook that sent with `wait_reply=False` and exited before its process was
  looked up, no `SO_PEERCRED`, a session whose socket isn't open yet) is taken at its word, as before sessions had
  sockets: dropping those would blind the phone, and a same-UID process spoofing one is the honest limit below.
* **Grants** (`grovylib/grants.py`, decided by `Registry.decide`): the user may run every command. Anyone else never
  a `user_only` command or one in `grants.NEVER` (reserved: `permission.answer`, `prompt.force`, `plugin.enable`,
  `grant.*`, `login.get`), whatever the files say, nor anything in **grovy's own folders** (below); the rest as rules in Claude Code's permission syntax decide:
  `command` or `command(resource)`, command globs (`session.*`, `*`), resources from the call's domain-type arguments
  (`grovy:session` by its canonical name; `grovy:page` by id and `SESSION/NAME`), `*` not crossing `/`, `**`
  crossing it, `?`, and a leading `self` = the caller's own session (made for paths, when a path type comes).
  Sources: built-in defaults (`allow: ["*"]`, permissive) → `~/.config/grovy/grants.json` (`allow`/`ask`/`deny`,
  plus `"sessions": {NAME: {...}}`, where a section under a session's old name keeps applying after a rename) → the
  session's own, given at `grovy new --allow/--ask/--deny/--strict` (before or after NAME PATH, up to the first `--`
  as typed, read from the raw command line since argparse drops a `--` right after PATH; everything after `--` is
  claude's, so a claude option whose value is "--deny" belongs there) and kept in sessions.json for its resumes. Any source with `"defaults": false` (`--strict`) drops the
  allow-all, so what no rule matches is denied. **A session's own grants only narrow** (`grants.Narrow`, since the
  phase 7c review): they decide among themselves (unmatched: allow, or deny with `"defaults": false`) and count only
  where stricter than grants.json and the defaults, so a session's own `allow` never re-allows what a strict
  grants.json leaves out. They may be a list of such layers (a session started by another carries its starter's
  own too: `grants.layers`). The built-in defaults also **ask** before `prompt.send`, `prompt.side.send`,
  `prompt.cancel`, `session.cancel`, `session.restart`, `session.stop`, `session.rename` and `session.remove` (and any
  command defined with `other_session=`, such as `taskmgr.process.stop`: see "Plugin commands") aimed
  at another session than the caller's (a condition, `grants.OTHER_SESSION`; `local` callers are outside every
  session, so they ask too, except for stopping, renaming or forgetting one, `grants.SESSION_ONLY` with
  `SESSION_OTHER_SESSION`: your terminal stays the way to stop a session when the phone can't, and a forwarded
  caller's hub checks its own sessions), except a session the caller started itself: `session.new` by a session (or a rule of
  one) records `starter: {session, created}` in the child's sessions.json entry (the starter's stable id is its
  `created`), kept across resume and Update (`resume_session` passes it on) and dropped when anyone else starts a
  session under that name (`start_session` records only what it is given). A condition sees it as each resource's
  `by` (CONDITION_INPUT): the starter's current name (a rename followed) while its `created` still matches, else null
  (it was forgotten and made again; another machine's session: always null, so the hub asks). A rule acts on its
  creator's authority, so it may stop its creator's child, but it never asks (`registry._clear`): on another
  session those calls are denied. A grants.json `allow` can't loosen any of this (ask beats allow), only
  `"defaults": false` with its own rules. Limit: a session restarted afresh under its old name (`session.new` on a
  stopped session's name keeps its entry, `created` included) is still the same starter. Per resource deny > ask > allow > unmatched (deny); a call naming
  several: any deny denies, any ask asks once listing them all; a call naming none is matched by rules without a
  resource only. grants.json binds every caller but the user, your terminal's `local` included. A grants.json that
  can't be read, or holds a bad rule, denies every call but the user's, saying why
  (fail closed; `grants.unreadable`: the error, a JSON one with its line and column, then "Fix ~/.config/grovy/
  grants.json; the phone still works, and as a last resort tmux kill-session -t =grovy-NAME stops a session", since
  the terminal's `grovy kill` is refused too; the phone's session list shows the same line, `/api/sessions`
  `grants_error`); it is re-read when it changes (mtime, size, inode). A rule may be `{"rule": "...", "when": TWIG}`:
  a **condition** (see "twig in grovy"), compiled and checked when the file is read (a bad one is a bad rule).
* **Ask** (`grovylib/asks.py`, `Store.grant_asks`, in memory only): the call is held and the phone is told (an SSE
  message carrying `ask`, and a push notification, with no session link for a caller outside one); the built-in extension `extensions/asks.js` (on `grovy.on("event")`, `grovy.sheetOpen` and
  `grovy.call("ask.list")`) shows who asks, the command, what it names, its arguments and the rule, with Allow once /
  Deny. An ask keeps the arguments as validated, except a function (an `fn` argument, rule.new's `fn`: compiled
  core by then) is shown as its twig text (`fns.text`, the exact form), which is what a person can judge; the card
  (and the palette's ask.answer confirm) lists one argument a line, those naming the target first, then the short
  ones (a rule's name), the long or many-line ones last, in full in a block that scrolls. Untrusted text shown for a
  consent has its invisible and bidi characters shown as markers (`⟨U+202E⟩`), and runs of 3+ blank lines or of 40+
  spaces as `⟨N blank lines⟩` / `⟨N spaces⟩`, as the approval cards' `vis` does (asks.js keeps a copy, a test checks
  they stay the same), so a name can't read as something else and nothing is pushed out of view below Allow. The answer is `ask.answer`, user-only: only the phone answers. A new ask never replaces an open sheet (it waits, counted
  until no sheet is open; a dismissed one stays counted in a badge, hidden while any sheet is open and drawn under
  the sheet layer), and Allow works only a second after its card appears. At most 5 asks wait at once per caller, and
  one push per caller every 30 s: a caller is its principal and identified session, so every `local` caller shares one
  bucket whatever session it claims. More are refused at once without bothering the phone. The answer covers that one call; first answer
  wins. On approval the grants are checked again before it runs (a deny meanwhile refuses it). **The consent is bound to
  what was shown**: the ask records the versions (`versions`, see "Objects") of the resources it names that have one
  (a domain type's `version_key`: `session:NAME`, which moves when the session stops or starts, is renamed or
  forgotten, not at every working/idle flip, so an OK about a busy session holds; and `page:ID`), and for a session
  its stable id too (`DomainType.ident`: its sessions.json `created`), so an OK given about one session never runs on
  another that took its name since (`grovy forget` + `grovy new` between two looks; for another machine's `pc:t1`,
  that machine's: its `/api/peer/resolve` also answers the `versions` there, and after an OK the hub asks again and
  refuses `conflict` if they moved, `peercmds.forward`); after the OK,
  under `Store.lock`, any that moved means the call doesn't run on it: it is asked again (the new ask's `note` says
  it changed, shown on the card), at most `registry.ASK_ROUNDS` (3) times in all, then
  `conflict`. The versions also go to the command (`Call.bound_version`), which checks them in its own critical
  section where it can: `page.remove` deletes only if the page is still the version you saw (and the caller's own
  `if_version` holds too: one never replaces the other), `session.rename` renames only if the session's is. For
  `session.stop/resume` (they act on tmux, outside grovy's state) the check is the one just before they run
  (`kill` holds `Store.lock` from the check across the bounded tmux kill; `forget` checks again in the critical
  section that removes the session). The caller waits as long
  as it said (`timeout` in a socket `cmd`, less a second so the answer arrives before it gives up; at most
  `PERMISSION_TIMEOUT`; 30 s when it didn't say); then, or when its connection closes, the call is refused
  (`denied`). When grovyd stops (Ctrl-C, or SIGTERM from systemd: the handler only starts a thread that ends
  `serve_forever`, so it takes no lock; SIGHUP, which `tmux respawn-pane -k` sends before starting the new daemon at
  once, still kills it outright, so the old one never holds the socket or port while the new one starts), every waiting ask is refused (`refuse_asks`; killed
  outright, the callers' connections close and their calls fail unrun), and none is ever restored. A decided ask
  stays listed an hour (`asks.KEEP`) with its arguments cut to 200 characters each, at most 20 per caller and 500 in
  all (oldest dropped first), so a caller that hangs up at once can't grow the table.
* **Older socket messages** (`grovyd.SESSION_MESSAGES`; no socket caller is the user, so this is every socket
  caller): `cmd` (the dispatcher), `hook` and `statusline` (see Hooks), `status` (always the daemon's pid, URL,
  certificate and claude path, which cleanup, update, setup, doctor and `grovy url` rely on; the session list only
  when `session.list` is allowed, else an `error` beside them), `rename`
  (`session.rename`), `page` (`page.new`/`page.list`/`page.remove`; no session given means the caller's own), `live`
  (a session's cards go to its own view, whatever the message names), `plugin` (the plugin is told the identified
  session, None for `local`, never what the message says), `refresh`, `peers`. Any other type is refused, so nothing
  new becomes reachable without being added to that list. The checks go through `Registry.gate`: the command's own
  argument checks first (arguments it would refuse are refused with its error; the older handler never sees them),
  then the grants. Their clients wait a second or two, so a grant's `ask` refuses them at once ("use the command
  form"), never an unanswerable push; `{type: cmd}` calls do ask. HTTP routes need the login cookie, so for sessions
  the sockets are the boundary.
* **What a session sees.** `session.get` returns the full view (events, pending permissions, queued prompts, side
  questions) to the user and to the session itself; another session or a `local` caller gets only the summary and
  pages, marked `limited`, as the older `status` message gave. Page sharing stays phone-only: neither `page.*` nor
  the older socket `page ls`/`publish` returns a share link's secret, only `shared: true/false`.
* **Honest limit.** Outside a container a session runs as your UID: it can connect to any session's socket, read
  `$STATE/token` and log in over HTTP, edit sessions.json or grants.json, or spoof another session's hooks from a
  process it starts outside its pane. A process that escapes its pane (`tmux new -d`, `systemd-run --user`, cron)
  counts as `local`, not as its session, so that session's own deny rules don't bind it (grants.json's top-level ones
  do). The older CLI verbs `grovy new/kill/resume/rename/forget` run the commands (phase 7c), but act on tmux and
  sessions.json directly when grovyd isn't running (or a session can make it look so by pointing `GROVY_STATE_DIR`
  elsewhere, though the pidfile check (`$STATE/grovyd.pid`) catches the same-folder spellings). A session started
  by another carries its starter's grants (its own and grants.json's sections for it) as narrowing layers, so it
  never gets more than its starter had; full delegation (handing on a chosen subset) comes later. These
  rules stop accidents and prompt injection going through grovy's commands, not code running as you (Claude Code's
  own permission prompts are that boundary). A container that mounts only the session's own socket (tups, later)
  enforces them.
* **Transports.** HTTP: `GET /api/cmd` (every command and domain type, with schemas), `GET /api/cmd/NAME`,
  `POST /api/cmd/NAME` (body = the arguments; `{"result": ...}`), `GET /api/cmd-complete?type=&prefix=`. Socket:
  `{"type": "cmd", "name", "args", "session", "cwd"}` → `{"result"}` or `{"error"}`; with `"progress": true` the
  client also reads interim lines before the answer: `{"asking": {id, command, why, note}}` when a grant holds the call
  for your OK on the phone (`Caller.on_ask`, called by `registry._clear` once the ask is open; nothing is written
  after the answer). `cmdclient.call(..., on_ask=fn)` sets it; older clients never see such a line. Page: `grovy.call(name, args)`
  (via `api()`, so it has the same request id and retry; a rejected call's Error has `.code` and `.data`). Python:
  `grovy.call(name, args, /, *, timeout=30, **args)` (`grovylib/cmdclient.py`, re-exported by `grovy.py`; raises
  `grovy.CommandError`; its own parameters are positional-only so a command's `name` argument still works). A
  socket timeout is reported as "no answer within Ns", not as a dead daemon.
* **CLI** (`grovylib/cmdcli.py`). `grovy NOUN VERB [args]` runs a command: positional arguments in the command's
  order, `--field VALUE` (typed by the schema: numbers, booleans with `--flag`/`--no-flag`, JSON for lists and
  objects, text for strings, nullable text and domain types; a boolean `--flag` takes the next word only if it is
  `true`/`false`; `--flag=no` etc. for the other spellings), `--field @FILE` (`@-` stdin, `@@` a literal @) for JSON-typed fields and for the
  text fields a command lists in `files` (`page.new --html`; a `--title @notes` stays text), `--timeout` (finite,
  0 < t ≤ a week, checked by `cmdclient.check_timeout` for every caller), `--json`
  (raw result on one line; an error as JSON on stdout too; without it, `grovylib/render.py`, below). `grovy call NAME '{json}'` and `grovy help [NOUN |
  NAME]`. `cli.main` asks the daemon (`command.get`, one round trip) only when the first word isn't one of the older
  subcommands, or for `page` with an operation other than `publish`/`rm`/`ls`; the older subcommands always win. With
  grovyd down, only grovy's own nouns (`cmdcli.CORE_NOUNS`) say grovyd isn't reachable; any other word (a typo, an
  older subcommand's operation, a plugin's noun) gets argparse's usage error. With grovyd up, a noun that has
  commands followed by a verb that isn't one (`grovy files lst .`) is `not_found` with `command.get`'s did-you-mean,
  never argparse's "invalid choice: 'files'". `grovy help twig` / `help watch` are topics (`helptopics.py`; twig's
  lists every built-in, a test checks against `twig.ARITY`); `grovy help ls` (an older subcommand) is its argparse
  help. Usage lines show an enum's values as they are typed (`--on_conflict fail|skip|replace`). Wherever a domain
  type other than a path is taken, a handle given as JSON (`{"$promise": "…"}`, as `--json` and the REPL show one) is
  its id (`cmdcli.handle_id`). Output into a pipe closed early (`… | head`) ends with exit 141 (SIGPIPE's), no
  traceback (`cli.main`). A read command's required `grovy:path` argument left out is `.` (`grovy files list`, as
  `ls`; `cmdcli.parse_args`, so the REPL and `grovy watch` too). A command whose last positional argument is a list of paths or words takes
  every word left (`grovy archive new out.tgz src docs`); as an option, one word is a list of one (`--from src`),
  and JSON (`--from '["a","b"]'`) still works. **`now`**: a twig argument (`--where`, a watch's
  `--map`/`--filter`) that names `now` freely is sent as its core with `let now = SECONDS;` around it
  (`cmdcli.with_now`: this machine's clock when the call is made, a number with a fraction), and `grovy twig EXPR`
  gets it in its env unless `--env` gives one. twig has no clock (it is deterministic); `now` is the frontend's, not
  a built-in. A watch's map keeps the `now` it was sent with: compare against a time in the value instead, or zip
  `{"every": …}` in a `--spec`.
* **One renderer** (`grovylib/render.py`) for `grovy NOUN VERB`, `grovy watch` and the REPL: a list of records with
  the same fields (or all holding the command's `columns`: a failed job's record has more) is a table (the command's `columns`, else the order a twig record literal or `pick` wrote them,
  `render.key_order`, else as they come; cut to the terminal's width only on a terminal, never in a pipe), a record
  `key  value` lines (nested values on one line when short), a list of scalars one a line, anything else indented
  JSON-like text; handles with their whole id, an Err `error CODE: message`, an Unknown `unknown: reason`, every
  string through `tui.safe` (control characters, and the invisible and bidi ones index.html's `INVIS` marks, as `?`) (a top-level string result is printed as it is by the CLI, as before). Numbers follow
  the `format` hint of the command's `returns` schema (`bytes` 4.0K in powers of 1024, `time` local time, a
  record's to the second, `duration` 1h02m); a field with no hint by its name when that is unambiguous
  (`render.FALLBACK`: `mtime created started ended last_seen …` time, `size rss bytes` bytes, `uptime elapsed`
  duration), so commands with no `returns` (files.list) read well too. `grovy watch` prints each change as the
  command prints it (a one-line value after `HH:MM:SS`, else a `── HH:MM:SS` line, then the value; an error on
  stderr); `--json` keeps the JSON lines. *Limits:* twig records have no key order (its spec: code-point order),
  so the order is recovered from the source only where it is visible (a record literal or `pick` list at the end
  of the last stage, through map/filter/let/if); a record built any other way shows its fields in code-point order.

### The page layer (phase 4)

The page is a frontend of the registry like the CLI (`index.html` "commands", between the sheets and New session).

* **Bindings.** A menu item that a daemon command does is a descriptor `{label, section, sub, danger, cmd, args,
  confirm, ok, done}` instead of `{…, run}`: `runEntry` (used by `ctxEntry`, so by every ⋯, right-click and settings
  menu, and by the palette) runs either kind. `runBinding` closes the sheet, asks first when the binding has `confirm`
  (the same `ask()` dialog and text as before, `ok` its button, danger-styled unless `danger: false`), calls the
  command, says an error, then `done(result)` and a refresh. Bound so far: *Pin/Unpin session* (`session.set`), *Stop
  session* (`session.stop`), *Resume session* and the Resume button (`session.resume`), *Remove from list* and the ✕ on
  an ended card (`session.remove`), *Rename* (`session.rename`, through its own form, below), a page's *Delete*
  (`page.remove`), and since phase 7c *Update session* (`session.restart` through grovy's own form, `BUILTIN_FORMS`:
  its "update anyway" step stays a second, explicit yes that sends `force`), the composer's Send and `/goal clear`
  and `grovy.send` (`prompt.send`), `/btw` (`prompt.side.send`), Interrupt (`session.cancel`), a queued message's
  cancel (`prompt.cancel`), a permission's or question's answer (`permission.answer`), New session
  (`session.new`), ⚙ → Model, Theme, Extensions, Login link (`model.set`, `theme.set`, `extension.set`,
  `login.get`), Restart grovy (`grovy.restart`), and in the extensions New issue / Finish issue (`issue.*`), New
  project (`project.*`), Report (`grovy.report.new`), Check now (`grovy.update.get {check}`) and a worktree's
  sessions stopped before it goes (`session.stop`). These use `cmdOrRoute(name, args, route, body, names)` (next to
  `api()`; each extension has its own few lines doing the same): the command, or the older route for another
  machine's session, prompt or permission (a `MACHINE:` name) and when grovyd answers that it has no such command (a
  page newer than its daemon: the page reloads at once, grovyd only when restarted). A refusal or any other error is
  never retried on the route. Labels, sections and confirmations are as before. Reads (history, the project and
  conversation lists, model and theme info) stay on their GET routes in the page.
* **Other machines.** A binding on a `pc:` session or page calls the command, which the hub forwards (see "Commands
  on other machines"). When that machine's grovy is older (`not_found` with `data.older`), or the hub is older than
  the page (`unavailable` "aren't supported yet"), `callCmd` uses the older route that does the same (`PEER_ROUTES`:
  kill, resume, rename, forget, page delete), which the hub forwards too, with or without `machine`. So does a
  binding on this machine's session or page when grovyd is older than the page (a bare `not found` for
  `/api/cmd/NAME`, or `not_found` "no command"); one with no older route (`session.set`: Pin) then says to restart
  grovy. `session.set`
  stays here (see Domain types). **The palette (only) asks the open session's machine**: with a `pc:` session open,
  `loadCmdList("pc")` fetches `GET /api/cmd?machine=pc` and takes it only when the reply says `machine: "pc"` (a hub
  older than the page ignores `?machine=` and sends its own); that machine's registry, never merged with this one's
  (the sheet says "Commands on pc"); its entries run (`?machine=pc`) and complete (`&machine=pc`) there. A machine
  that can't list them (offline, older) gives this machine's list. A command picked from pc's list runs on pc or not
  at all: if pc's list can't be had by then, `runCommand` says pc isn't reachable and stops (never this machine's
  command of the same name). The machine is fixed when the form opens and passed down (`cmdForm`, `cmdField`'s
  completions, `confirmText`, `submitCmd`, `callCmd`), never read again from the list (a reload meanwhile can't move
  it); the form's title and the confirm say "on pc". A key bound with `grovy.key(combo, "name")`, a menu
  and `runCommand(name)` run on this machine whatever session is open (`runCommand(name, args, {machine})` for another). `grovy.call(name, args, {machine})` runs any command on a machine.
* **Every command in the palette.** The palette fetches `GET /api/cmd` (once per page, refreshed each time it opens).
  Rule, so the list doesn't flood: grovy's own items, page commands (`grovy.define`) and jumps are listed as before;
  **grovyd's commands appear only once something is typed**, matched by substring of name or doc (never the loose
  subsequence menu items get), ranked after every other match, under the section *Command*; *All commands…* lists them
  all by noun (a command's section name isn't searched, or "co" would list them all). None is hidden: every command is
  the user's to run (they run as you). Picking one calls
  `runCommand(name, args)`: a `grovy.interactive` replacement (or grovy's own, `BUILTIN_FORMS`: `session.rename` is the
  rename sheet) if there is one; else a command with no arguments runs at once; else `cmdForm` builds a form from the
  schema. `runCommand` always has `GET /api/cmd` first (if it can't be fetched, nothing runs). Fields: a choice for
  `enum`, yes/no for booleans (both start on an empty entry, "—" for an optional one, which leaves it out, and
  "choose…" for a required one, which the form refuses until chosen: a Run never picks a value nobody chose, so
  `ask.answer` can't allow a call by default), a number box for numbers
  (integers checked), a text box (a textarea when `maxLength` is over 300 or absent) for strings, a text box with
  suggestion chips from `/api/cmd-complete` for domain types (narrowed as you type; a required `grovy:session` starts
  as the open session), and a JSON box for anything nested. Empty optional fields are left out (the command's
  defaults apply). Asked first (`mustConfirm`): a destructive command, and one only you may run that isn't a read
  (`ask.answer`). The question lists the arguments it will run with, one per line, domain-typed ones first
  (`session: alpha`: a picked suggestion can't swap the target unseen), and, for `ask.answer`, who asks to run what
  (from `ask.list`): the resources it names first, then each argument on its own line, each value cut on its own (the
  asker chooses the key order, so a long first value can't push the target out of view), in a block that scrolls; if
  `ask.list` can't be read it says it couldn't look the call up. No returns to the form as filled in. An error stays in the form, its message and `(code)`. A result that is a scalar (or null) is a toast; a list of
  objects is a table (the command's `columns`, else the first row's keys; three or fewer columns as a table, more as
  cards); a flat object is key/value rows; anything else indented JSON.
* **Page commands** (`grovy.define(name, run, {doc, label, args})`) are the page's own: in the palette, bindable with
  `grovy.key(combo, "name")`, never seen by the CLI or agents. From an extension the name is made to start with the
  extension's (`setup` gets a `grovy` whose `define` prefixes it, unless the name already starts with it); from
  custom.js (or `window.grovy`) it is free. That naming is tidiness, not protection: page code is trusted, and could
  call anything anyway. Names are `noun.verb`; none may use one of grovy's own nouns (`CORE_NOUNS`), and where a
  plugin's daemon command has the same name the daemon command is the one run. `args` is a schema in the same subset,
  for a form; a page command runs at once only with no arguments, or when it has required ones and all are bound.
  Its arguments are checked against `args` (`wcheck`, strict: grovyd's verdicts) and get its defaults before `run`
  sees them, however it was run (palette form, menu or key); a refusal is said like a command's error. A
  `grovy.key` bound to a name that is neither grovyd's command nor a page command is warned about in the console
  once this machine's list is loaded at start-up.
* **`grovy.interactive(name, fn)`** replaces the generated form for a command (grovyd's or a page one): `fn(args,
  {form})` gets the bound arguments and does its own asking (then `grovy.call`); `form()` opens the generated form
  instead. It takes over everything the form did, confirming a destructive command included. A failure it throws (or
  rejects with) is said like a command's error. The last one registered wins.
* **Live cards stay as they are** (Live events in a session's history, drawn by `liveNode`), not moved onto
  watches: following each card would take one `/api/watch` stream per card, and a client keeps at most 16
  (`WATCH_PER_CLIENT`), while a session can show more cards than that; and a card is part of the conversation's
  history (logged, replayed after a restart, scrolled back to), which a watch's value isn't. That needs a page-side
  watch multiplexer first.

**Limitations (phases 1–7).** The older routes stay beside the commands, calling the
same Store methods (and helpers: `routecmds.projects_listing`, `grovyd.restart_daemon`), not the dispatcher; `page.new` over HTTP is limited by `MAX_BODY` (256 KB), the socket takes up
to the page limit. Plugins' older routes and `grovy x` aren't commands (their commands are, below), so grants can't
name those (`grovy x share` and `grovy x doc note` are checked as the commands they do, `cmd.check`; a user plugin's
verb is gated only if it calls that); live cards aren't commands yet. No UI for grants yet (the file, or `grovy new` flags); the New session
sheet gives none.

### Plugin commands (phase 5)

Plugins define commands and domain types through their `Api` (`grovylib/plugins.py`; `examples/plugin.py` documents
it), and grovy's built-in plugins offer their actions this way.

* **`grovy.define(name, fn, args=, doc=, read=, depends=, caller_independent=, volatile=, destructive=, user_only=,
  handles=, returns=, columns=, positional=, files=, every=)`** (also a decorator) defines `PLUGIN.NAME` on
  `Store.registry`, owned by `plugin:NAME` (never grovy's own owner, so unloading a plugin, whatever its name, can't
  remove a core command: `Registry.remove_owner` refuses anything but a `plugin:` owner): its name is put in front unless it is there already, so a plugin's names can't collide with
  another's or grovy's. A plugin named after one of grovy's nouns (`plugins.CORE_NOUNS`: `session`, `page`, ...) or
  starting with a digit can't define any (its load fails). A verb outside `registry.VERBS` loads, with a warning in the
  log and in `plugin.list` (`Plugins.warnings`); `plugins.QUIET_VERBS` (`pull push fetch merge`, what a remote does:
  git, GitHub and Overleaf have no better word) don't warn. `args` is the object schema, or just its properties (each
  without a `default` required); `depends` a list of invalidation keys (never a function: it would run in grovy's
  watch machinery); other options as `registry.Command`. Only inside `setup()`; a bad schema or an unknown option fails
  the load.
* **Running one.** `fn(call)` runs like a route (`Plugins._bounded`): a thread of its own, one of the 8 shared slots
  (none free: `unavailable`), the 30 s deadline (`unavailable` after it), never under `Store.lock`. Two slots are kept
  for the user (`USER_RESERVED`: the phone's routes and commands), and any other caller (a session, `local`, a
  watch's recompute as `grovy`, a session's `grovy x`) holds at most 3 at once (`OTHER_PER_CALLER`), so sessions and
  hung threads can't lock the phone out. grovy itself (every shared watch recomputes as `grovy`) has no per-caller
  cap, its pool (`objects.POOL`) bounds it; and a recompute that finds no slot (`unavailable`) is never kept as the
  watch's value: it is tried again a second later (`objects.RETRY_AFTER`), so watchers see the last real value. A read may set `every` (seconds): a watch over it is recomputed at most that
  often (the git reads: 5 s, since they depend on `session:S`, touched at every hook event; doc: 2 s). It gets a
  `PluginCall`: `args`, `caller`, `session` (the identified calling session), `cwd`, `deadline`, and `method` "CALL",
  `query` and `body` both the arguments, so **a route's function serves as a command's unchanged**: the built-in plugins
  define each command on the very function their older route runs, so the two can't drift apart. It returns a JSON
  value or raises `grovy.Error` (`CmdError`); a route's `(status, value)` answer works too (a status of 300 or more
  becomes the matching error code, `value["error"]` the message, the other keys its data). Any other exception, a
  result that isn't JSON, over 4 MB, or not matching `returns` is `failed` for that call: plugin results are checked at
  the boundary, always.
* **`grovy.type(name, schema, resolve, complete, doc, in_session=, listed_by=)`** defines `PLUGIN:NAME`; `resolve(value, call)` and
  `complete(prefix, call)` run like a command (a failing `complete` lists nothing). `in_session=True`: its canonical
  values are `SESSION/...`, and a call naming one names that `grovy:session` too (`DomainType.also`), so grants on the
  session, the defaults' asks about another session (below) and an ask's consent (the session's version and stable id)
  see it. Declarative on purpose: no plugin code runs inside the dispatcher's decision.
* **`other_session="ask" | "ask_sessions"`** (an option of `define`, core commands too: `registry.Command`): the
  built-in defaults ask before the command acts on what belongs to another session than the caller's, exactly as for
  grovy's own (`grants.OTHER_SESSION_ASKS`: `"ask"` like typing into one, `CROSS_SESSION`, `local` callers asked too;
  `"ask_sessions"` like stopping one, `SESSION_ONLY`, only a session acting on another's), except a session the caller
  started. Part of the defaults (`grants.declared`, inserted right after them by `grants.sources`): `"defaults": false`
  drops it, an `allow` can't loosen it. Shown in `command.get` as `other_session`.
* **`full_power=True`**, **`rest=True`** (options of `define`): the command gives its caller your full power
  (exec.new: see "Running programs"; `grants.FULL_POWER`, checked in `Registry.decide` after the grants allowed it),
  and its last positional list takes the rest of the command line verbatim (`cmdcli.split_rest`). Shown in
  `command.get`.
* **`grovy.fn(input=, doc=)`, `grovy.where(call, items, label=)`**: a twig function argument's schema, and a list
  through the call's own `where`/`sort_by`, as grovy's list commands do (`fns.apply_list`, on the caller's budget).
* **`grovy.watched(key)`** says whether a live watch depends on an invalidation key now (`Objects.watched`), so a
  plugin that must look for changes itself samples only while someone looks; **`grovy.panes(fresh=False)`** is
  `{pane pid: session}` for this grovyd's sessions (`Store.panes`, the identity cache; raises when tmux can't answer).
  **`grovy.mine(caller, session)`**: whether that session is the caller's own (the user; the session itself; one it
  started, `registry._started_by`; a rule as its creator), for what a read shows only them (taskmgr's command lines).
* **`grovy.call(name, args, caller=None)`**: any command, as the principal `plugin:NAME` (grants decide as for any
  caller that isn't the user; `user_only` commands are refused), or on behalf of a `caller` the plugin was given
  (`call.caller`): what that caller may do, never more. Never as the user on its own.
* **`grovy.cell(value, ttl=, caller=)`, `grovy.stream(name=, type=, ttl=, path=, caller=)`,
  `grovy.promise(caller=, ttl=)`, `grovy.invalidate(*keys)`** reach `Store.objects`: a cell (`.handle`, `.set`,
  `.remove`), a stream (open, written with `.write`/`.close`; or a path-backed one, its original bytes or nothing;
  `.handle`, `.url` = `/api/stream/ID`) and a promise (`.handle`, `.resolve(value)`, `.reject(code, message)`, once;
  the Resolver never leaves the plugin), made by `plugin:NAME` (`stream.new`/`cell.new`/`promise.new` origins,
  re-checked on access as every handle's), lost on a restart (an open stream fails, a pending promise is rejected
  `interrupted`). With `caller=` (a call the plugin was given, or its `.caller`; never grovy's own recompute) the
  object is that caller's: its origin is the call's own command and resources (or, for a bare caller, `cell.new`...),
  so revoking that caller's grant revokes the object, and a stream counts against that caller's share. Not a new
  primitive: the phase-3 objects, reachable from a plugin. `invalidate` recomputes the watches over read commands that
  depend on those keys.
* **`grovy.principal(caller)`**: a stable id for who a caller is, to own things across restarts and renames: `user`,
  `local`, `session:<its sessions.json created>` (the same session whatever its name; a new session of the old name is
  someone else), `peer:HUB/...`, `plugin:NAME`; a rule's is its creator's. None when it can't be told (no stable id,
  sessions.json unreadable): such a caller owns nothing. **`grovy.jobs(noun, run)`**: the job
  helper below.
* **`grovy.watched(key)`**: whether a watch someone follows depends on `key` now (`Objects.watched`): a poller works only for what is watched.
* **`grovy.authorize(call, [(type, value)])`**: what the grants say about the call's caller running that same command
  on more resources than its arguments named (`Registry.decide`): `(allow|ask|deny, why)`. It never asks anyone. The
  files plugin uses it with `("grovy:tree", PATH)` (`grants.TREE`: a folder and everything below it).
* **`grovy.fn(input=, doc=)`, `grovy.where(call, items, label=)`**: a twig function argument's schema, and a list
  through the call's own `where`/`sort_by` as grovy's list commands do it (`fns.apply_list`, the caller's budget;
  `invalid` / `unavailable` as there). Without them a plugin would have to import grovylib to filter.
* **Unloading** (`Plugins.unload(name)`, and a plugin whose `setup()` fails) removes everything it registered: handlers,
  routes, its `grovy x` command, its commands and types (`Registry.remove_owner`), its file offers, and its `Api`
  stops working. There is no live reload: a daemon restart loads plugins again.
* **`plugin.list`** (core, read): every plugin, loaded (its commands and warnings) or failed (why).
* **`grovy.download`** stays as it is (`/xfile/TOKEN`, the current file, the `file` widget's URL): moving it onto
  path-backed streams would change what a tap downloads (the file as it was offered, or a `conflict` once it changed)
  and the URL the widget checks; a plugin that wants that uses `grovy.stream(path=...)`.

**The built-in plugins' commands** (the older routes stay, calling the same functions; the extensions call the command
for a session on this machine and the route for another machine's (they were written before commands crossed
machines; the route still works), or when the daemon has no such command, e.g. a plugin of the user's own replacing
the built-in). Reads are `read` and
`caller_independent`, with `depends`; writes invalidate those keys.

| plugin | reads | writes | yours alone (`user_only`) |
|---|---|---|---|
| git | `git.link.get` (which names are refs, commits, files), `git.file.get`, `git.graph.get`, `git.ahead.get`, `git.commit.get` (on `session:S`, `git:S`) | `git.fetch` | `git.push`, `git.pull` |
| github | `github.inbox.get`, `github.pr.list`, `github.pr.get`, `github.pr.diff.get`, `github.review.get`, `github.link.get` (on `github`) | | `github.pr.merge` (destructive), `github.draft.set`, `github.draft.send` (post the review), `github.review.start`, `github.review.stop` (destructive) |
| worktrees | `worktrees.list` (on `worktrees`) | `worktrees.new` | `worktrees.remove` (destructive) |
| doc | `doc.list`, `doc.get` (on `doc`, `session:S`) | `doc.comment.new`, `doc.reply.new` | `doc.set`, `doc.comment.remove` (destructive) |
| overleaf | `overleaf.get` (on `session:S`, `git:S`) | | `overleaf.pull`, `overleaf.push` |
| share | | `share.new` (the `file` widget for a path) | |
| files | `files.list` (on `files:PATH`) | `files.get` (makes the content's stream: not a read) | |
| transfer | `transfer.get` (on `transfer:ID`), `transfer.list` (on `transfer`): caller-dependent (owner or you) | `transfer.new`, `transfer.cancel`, `transfer.remove` (destructive) | |
| taskmgr | `taskmgr.process.list`, `taskmgr.process.get` (on `taskmgr`; not caller-independent) | `taskmgr.process.stop` (destructive; asks across sessions) | |

**What runs for whom.** The plugins learn who calls (a route is always the phone; a command's `call.caller`):
* Only the user viewing a PR (`github.pr.get`, `github.inbox.get` from the phone) ends the review sessions of merged
  or closed PRs (the lazy close, which deletes their worktrees): never a session or a watch's recompute.
* One push, fetch or pull at a time, whoever asks (two `fetch --prune` race on the refs; a pull checks the upstream
  it showed). A fetch anyone but the user asks for is refused while one runs, and runs for a repository (its common
  git dir, whichever folder of it) at most every 60 s, counted from when one actually starts (`conflict` sooner), so
  a session rarely holds the lock when you tap Push or Pull. Of the git plugin's 3 heavy views (graph, ahead, commit,
  push, fetch, pull), anyone but the user holds at most 2: the phone always has one.
* `overleaf.get` for anyone but the user runs no `git status` when the repository's own config defines a filter
  (its clean command would run): the uncommitted files are then `null` (unknown). The other plugins' reads already
  check (`git.py` `changes()`, worktrees' `uncommitted()`), or run no filtering command.
* `worktrees.new` for anyone but the user runs git with `core.hooksPath=/dev/null` and refuses a repository whose
  own config defines a filter: the repository's hooks and filters never run inside the daemon, outside Claude Code's
  prompts. A name or base starting with `-` is refused, and every path and branch goes after `--`.
* Reads stay fresh whoever writes: doc reads depend on `doc` (invalidated by every note or document write: route,
  command or `grovy x doc note`) and `session:S`; github reads on `github` (invalidated whenever the plugin saves a
  draft, review or preference).

**From your own terminal** you are not the user: a command there is `local` (see "Who is calling"). So a `doc` note
you add with `grovy doc comment new` is authored "claude", and every `user_only` plugin command (`git.push`/`pull`,
`doc.set`, `doc.comment.remove`, `worktrees.remove`, `overleaf.pull`/`push`, `github.pr.merge`, `github.draft.*`,
`github.review.start`/`stop`) is refused: those are on the phone only.

**A page newer than its daemon** (the page and extensions reload at once; the daemon only when restarted): an
extension falls back to the route when the command is unknown (`not_found` "no command ...") or the daemon answers a
bare `not found` (one from before commands).

What is `user_only` follows one rule: what publishes with the user's credentials, changes their working tree or their
words, or posts as them ("Claude drafts, the user posts", see "GitHub") is the user's decision. A session runs as the
user's UID and can do much of it with its own tools, but then under Claude Code's own permission prompts; a grovy
command would skip those, so it doesn't offer them to anyone but the phone. A `doc` note or reply is the user's when
the phone adds it and Claude's when anyone else does (`author` from the caller, never from the arguments).

**Rules, plugins and the page together (phases 4, 5, 6b).** A rule's plugin calls take its creator's share of the
plugin slots (`plugins._slot_key`: all rules of one session share that session's share; all rules you made share
one, never the phone's reserve). A rule never asks on any path, a plugin's delegated call included (`registry._clear`
refuses the ask for any rule caller). A plugin can't pass grovy's own principal on (a caller-independent read's
recompute): `Api.call(caller=<grovy>)` is refused, since a read shared by everyone acts for no one. `notification` is
one of grovy's nouns in both `CORE_NOUNS`. A repeated ask shows why it came back (`note`), on the card and in the
palette's confirm. `session.stop` and `session.remove` check the version an OK was given on, like `session.rename`.

**Phases 4 and 5 together.** The palette rebuilds its command entries from a fresh `GET /api/cmd` at every opening,
so plugin commands loaded (or gone) since the last one show at once, and a daemon command hides a page command of the
same name immediately. A schema type list that allows text (`["integer", "string"]`) is a text field. The page and the
daemon refuse the same nouns for page and plugin commands (`CORE_NOUNS`, kept equal by a test). Limitation: some
user-only plugin commands need values only their own pane shows (a head SHA, a draft `version`, a `confirm` token:
`git.push/pull`, `github.pr.merge`, `github.draft.send`, `github.review.start`, `worktrees.remove`). Since phase 7c
their extensions register `grovy.interactive` forms that open their own pane (see below), so the palette's entries
for them open where those values are shown.

### Jobs and transfers (shell phase 4)

**Jobs** (`grovylib/jobs.py`, `grovy.jobs(noun, run, cleanup=)`) are composed from the objects, not a primitive
(docs/commands.md §3): a **record** in the plugin's `data_dir()/jobs.json`, a **cell** with its view, a **stream** of
JSON lines (its log), a **promise** of its result, and two **Callables**, `watch` (`NOUN.get {NOUN: ID}`) and
`cancel` (`NOUN.cancel {NOUN: ID}`). The cell, stream and promise are made with `caller=` the starting call, so they
are the caller's (revoking the caller's grant for that command on those resources revokes them).
* A plugin's first kind of job ever made keeps `data_dir()/jobs.json` (which one is remembered in
  `data_dir()/jobs.kind`, so the order kinds are made in later doesn't matter); another kind (the http plugin's
  downloads beside its servers) gets `data_dir()/jobs-NOUN/`. Options `running_owner` (at most that many of one
  owner's running at once, the rest queued while others' start) and `user_free` (the user's never wait and don't
  count against `running`). `jobs.new(call, args, progress, context=obj)`: `ctx.context` is `obj`, in
  memory only (the call, to re-check its authority as the job goes).
* `run(ctx)` runs on a thread of the helper's own: not the caller's connection, not a plugin slot, no 30 s deadline.
  A frontend that disconnects (a CLI killed, a phone that closes the tab) leaves it running. At most `RUNNING` (2)
  of one kind run at once; the rest are `queued`. ctx: `args`, `id`, `progress(**fields)` (merged into the record;
  watchers hear at most every 0.25 s, the last change of a burst at the end of that interval even if nothing
  follows, and the end at once; one publish at a time per kind, taking the view and setting the cell in the same
  order, so an older view never lands after a newer one; jobs.json is rewritten on every state change and at most
  every 2 s for progress), `log(record)` (at most 8 MB of records per job: past it they are dropped and `log_full` says so; the counts stay
  whole), `check()`/`cancelled()` (cancel asked, or the plugin unloaded), `partial_name(name)`/`partial(path)`/
  `settled(path)`, `Failed(message, data)`. Options: `running` (how many at once), `prefix` (the commands' and
  invalidation keys' prefix when it isn't the noun: `http.server`), `cancel_verb` (`stop`), `present(view, record)`
  (the view as the plugin shows it, for every reader: commands, cell, promise), `on_interrupted(record)` (called once
  per job that was queued or running when grovyd stopped, as the next start marks it `interrupted`, before that is
  saved: `record["was"]` is the state it had; exec kills the process group it left). `ctx.progress_now(**f)` is
  `progress` written to disk before it returns (a process id a restart needs), and `jobs.new(..., private=)` gives
  `ctx.private`: memory only, never saved or shown (the caller, secrets), dropped when the job ends. A job that ends after its plugin
  was unloaded leaves its record untouched (grovyd is going: the next start says `interrupted`).
* The promise is settled and the log ended **on the Resolver's and Writer's authority alone**
  (`promise_settle`/`stream_finish` with `check=False`, from `PluginPromise`/`PluginStream`): a grant revoked while
  the job ran (or its session gone) must not leave the promise pending and the log open for ever. Whoever reads them
  is checked against their origin then, as always.
* States `queued → running → done | failed | cancelled`, or `interrupted`. The record is final (saved, watchers told)
  before the promise settles: whoever waits on the promise reads a final record. `done` resolves the promise with
  the final view; the rest reject it (`failed`, with the reason). A `Failed`'s data is merged into the record.
* **At most once.** A job queued or running when grovyd stopped is `interrupted` at the next start: never resumed, never
  re-run. Its partial outputs are removed: the journal `ID.partial` holds the ones in flight (one descriptor per
  job, one JSON string per line, so no byte of a name, a newline included, can split one), each appended right after
  the job created it (O_EXCL) and dropped once it is placed or removed (several at once: `ctx.settled(*paths)`, one
  rewrite in place with pwrite then truncate). At start, every journal left is cleaned (whether or not jobs.json still has its record), and only a path
  whose name is `.NAME~N.grovy-ID.part` (NAME cut to 110 characters, N a counter unique in the job, so names
  sharing a long start never collide in a batch) for that very job and is a file or a link is ever unlinked. Its pending promise
  and open log are rejected/failed by the objects' own restart rules; its cell is gone, so the record loses its
  `state` handle (`NOUN.get` still answers). The journal isn't fsynced, and a create is journalled just after it: a
  crash or power cut in between can leave one `.NAME~N.grovy-ID.part` behind. A jobs.json that can't be read is
  moved aside (`jobs.json.unreadable-TIME`, logged), never overwritten: its records are lost, its partials still
  cleaned.
* **Who.** Owned by `grovy.principal(caller)`. Only the owner and you see, cancel or remove one; for anyone else it
  doesn't exist (`not_found`, as rules). A rule acts as its creator: it can watch its creator's jobs. A caller with no
  stable principal can't start one (`unavailable`). Per owner other than you: 200 records, 8 queued or running,
  calls at once included (a slot is reserved under the lock before the handles are made; a `new` that fails
  removes what it made). Finished records are kept 7 days (dropped at the next start or `new`). `NOUN.remove`
  removes its cell, log and promise too when they were made since grovyd started; older ones live out their TTLs
  (a day after their last change), so an old record may name handles that are gone.
* **Ownership of a forwarded caller is name-based.** A call another machine forwards arrives as
  `peer:HUB/session:NAME` (the peer protocol names a hub's session by its name, attested by the hub): a job pc runs
  for hub's session `a` is owned by that string, so a later hub session given the name `a` owns it too (sees,
  cancels, removes it). The user (`user`) and rules (`peer:HUB/rule:ID@CREATOR`) are unaffected. Fixing it needs
  the hub to send a stable id (a peer-protocol change, not made here; docs/shell-findings.md).

**Waiting for a job from a script or the CLI.** `cmdclient.call(name, args, wait=True | SECONDS)` (`grovy.call`;
the CLI's `--wait` / `--wait=SECONDS` after any command, through `cmdclient.wait_flag`) runs the command, takes the
promise its result hands out (`result: {"$promise": ID}`, `cmdclient.promise_of`), and follows it with `promise.get
--wait 25` until it settles (`cmdclient.settle`): the value it resolved with is the answer (a transfer's final
record), a rejection is raised with its own code (so the exit status is the settlement's: `conflict` 5, `failed` 1,
...), and a wait that runs out is `unavailable` (still pending: the job goes on, never a guess). A result with no
promise is `invalid` (the command ran: `data.result` is its answer). A command with an argument of its own named
`wait` (promise.get, stream.get) keeps it. Nothing new on the daemon: only public commands.

**Transfers** (`plugins/transfer.py`, built-in): `transfer.new {from, to, on_conflict: fail|skip|replace}` (both
`grovy:path`, so a grant on `transfer.new` is checked on each, canonical; it makes handles, so it needs a grant that
allows, never one that asks; a folder is also decided as `grovy:tree` on `from` (all it reads) and `to` (all it may
write below): a deny or ask rule on anything inside refuses it, as for files.remove, and grovy's own folders are never
read or written for anyone but you, "Files and the twig shell") answers at once with `{transfer, state ($watch), log ($stream), result ($promise),
cancel, watch}`. `transfer.get` (read, watchable, on `transfer:ID`), `transfer.list` (read, `where`/`sort_by`, on
`transfer`), `transfer.cancel`, `transfer.remove` (finished ones only: `conflict` otherwise). The domain type
`transfer:job` resolves only the caller's own (you: all).
* `to` is the copy's own path; a folder that exists there is merged into. Refused before starting: `from` missing
  (`not_found`), not a file or folder, `from`/`to` overlapping (`invalid`), `to`'s folder missing (`not_found`), a
  file where a folder goes or the reverse (`conflict`, `data.to`).
* Record: `state`, `bytes` (bytes of files placed and of the one being written; a file that fails or is cancelled
  gives its bytes back; Known: once `interrupted` it is unknown, saying why: it was saved up to 2 s before grovyd
  stopped and counted the file being written, removed since, so it is no measure of what is on disk), `total` and `files.total` (Known: `{"$unknown": {"reason": "counting"}}` until the source
  is counted, then exact), `files {done, failed, skipped}`, `conflicts`, and on failure `failures` and `conflicted`
  (the first 100 of each; every one is in the log). No rate or ETA is shown: nothing is made up.
* First the source tree is counted, walked with the same descriptors as the copy (no link followed), and, for
  `fail`, every conflict found: a file or link where a file goes, anything but a real folder where a folder goes
  (nothing under such a folder is looked at). If any, it fails with nothing written. Something in the way (found
  first, or appearing while copying with `fail`) fails it with the code `conflict` (its record's `error.code` and its
  promise's rejection), as `files.new`/`files.rename` say it; any other failure is `failed` (`JobFailed(message, data,
  code)` in the job helper).
  Then each file is written to `.NAME~N.grovy-ID.part` beside its destination (O_EXCL), its mode and mtime set,
  fsynced, and placed: `replace` renames over; `fail`/`skip` hard-link into place only if nothing is there, so a file that
  appeared since the count is never clobbered (it stops a `fail` transfer, is skipped by `skip`); where hard links
  aren't supported, a check then a rename (a narrow race). **Batches**: small files (under 1 MB) are written to
  their temporary names up to 128 files, 32 MB or 2 s at a time, then fsynced together (32 threads: the file
  system commits concurrent fsyncs together), then placed, then every folder written to fsynced, and only then
  logged and counted `done`; a bigger file (or a link) is its own batch, after what is pending. So a file never has
  its final name before its bytes are on disk, and `done` (of a file, and of the transfer) is said only after every
  rename and fsync. 20,000 files of 500 bytes (200 folders, ext4, one NVMe disk): 25.2 s before (fsync then place,
  one file at a time), 5.2 s now; `cp -r` (no fsync) 0.8 s. `syncfs` per batch was faster still (about 1.8 s vs 2.6 s
  in a bare loop) but flushes everyone's writes on that file system and reports errors per file system, not per
  file: not used. A source file whose size or mtime changed while it was read fails (never a
  mix of two versions). A file is opened `O_NONBLOCK | O_NOFOLLOW` and must be the same regular file (device,
  inode) its lstat saw, then read blocking: a fifo swapped in can't hang the job. Links are copied as links; other
  kinds (fifos, devices) fail. A new folder gets its mode last.
* **No escape through links.** Both roots are opened from `/` one component at a time with `O_NOFOLLOW`, and every
  file and folder below relative to its folder's descriptor, never following a link: a link in the destination tree
  (or one swapped in after grants saw the canonical path) fails that entry (`not a folder at the destination`, the
  entries under it counted as failed) instead of writing through it.
* Partial failure: each failed entry is a log record and counted; the transfer goes on, then ends `failed`
  ("N of M failed"). Cancel: checked between chunks (1 MB) and entries; the file being written and the small files
  written but not yet placed (the batch, at most 128) are removed, what was placed stays (the log lists it). Log records: `{path, status: done|skipped|failed|conflict, bytes?, error?,
  replaced?}`, one per line; a log that can't take more says so in the record's `log_full`. A name that isn't
  UTF-8 is copied as it is, and shown in the log and the record with its odd bytes as `\xNN` (a backslash, x, two hex
  digits). A file written but not placed (a conflict at the last moment, a failed rename) gives its bytes back.
* On another machine: `transfer.new --machine pc` runs on pc with both paths there; the handles come back as hub
  handles (watchable, `promise.get` and `stream.get` routed there). The Callables it returns (`cancel`, `watch`) name
  no machine: on the hub they must be called with `--machine pc` (docs/shell-findings.md).

**`promise.get {promise, wait}`** (core, read, caller-independent, on `promise:ID`): a promise's `{state, value |
error}` after its origin is checked; with `wait` (seconds, at most 3600) once it settles or the wait is over (still
`pending` then: never a guess). A watch may not pass `wait`. The domain type `grovy:promise` takes a hub handle
standing for a peer's promise and routes the call there, as `grovy:stream` does.

### HTTP servers (shell phase 6)

**`plugins/http.py`** (built-in, through the plugin Api only): a static file server as a job (the helper above,
noun `server`, prefix `http.server`, cancel verb `stop`, `present` mapping the job's states).
`http.server.new {root: grovy:path, bind = "127.0.0.1", port = 0, listing = false}` (`handles`: needs a grant that
allows) binds the port **in the call** (so a port in use is `conflict` with `data {address, port}`, an address not
of this machine `invalid`, another bind error `failed` with `data.errno`, a `bind` that isn't an IP literal
`invalid`), then starts the job, hands it the bound socket, and answers `{server, url, address, port, state
($watch), requests ($stream: the log), result ($promise), stop, watch}`. `url` is a **capability**:
`http://ADDRESS:PORT/SECRET/`, SECRET 32 random hex characters made per server. `http.server.get` (read, on
`http.server:ID`), `.list` (`where`/`sort_by`, on `http.server`), `.stop` (waits until the port is closed, at most
5 s), `.remove` (stopped ones). Domain type `http:server`, owner-only as every job.
* **States** `starting` (queued, or running before it serves) → `serving` → `stopped` (stop; its promise resolves
  with the final record) | `failed` (the grant revoked, an unexpected error) | `interrupted` (grovyd restarted: never
  restarted on its own; the port was released with the process). Record: `root`, `bind`/`address`, `port` (the
  real one), `url` (loopback for `0.0.0.0`/`::`), `listing`, `served`, `bytes`, `connections`, `last_request`,
  `last_error` (the last 5xx, why). The request log is one JSON line per answered request: `{time, method, path,
  status, bytes, remote}` (the job log's 8 MB cap applies; counts stay whole).
* **The URL is the capability.** A loopback port is open to every account on the machine (a shared host has many;
  the peers' design refused loopback ports for that reason, see "Other machines"), so loopback alone protects
  nothing. Every request must start with `/SECRET/` (compared in constant time, `hmac.compare_digest`); anything
  else is 404 before the grants or the file system are looked at (`/SECRET` alone redirects to `/SECRET/`).
  Whoever has the URL can read what it serves: it is in the record (owner-only) and nowhere else; the request log
  records paths after the secret, and requests without it as `(without the server's secret)`. A redirect or a
  listing's links keep it (relative links, `Location` built with it).
* **Host.** A `Host` header that isn't an IP literal, `localhost`, or carries another port is 400: a page on an
  attacker's domain that rebinds its DNS to 127.0.0.1 is refused even before the secret (which it doesn't have
  either). Serving on a LAN address means visiting it by IP, not by name.
* **Who may start one.** Under the default grants (permissive) a session may serve any folder its grants allow,
  `~` included, without asking you: the secret keeps other accounts out, not the session's own reach. A declared
  "ask by default" doesn't fit yet: `other_session` asks only across sessions, and an ask can't cover a command that
  makes handles (each handle's origin is re-checked later, where an ask is a deny), nor `grovy.authorized`'s
  re-checks. To require your OK, grant it: `{"deny": ["http.server.new"]}` for sessions, or name folders
  (`{"allow": ["http.server.new(~/sites/**)"], "deny": ["http.server.new"]}`). docs/shell-findings.md.
* **Exposure is yours.** `bind` is a `user_only_args` argument (now passable to `grovy.define`): anyone but you
  (a session, your terminal, a rule, another machine's caller) gets 127.0.0.1 and can't name an address at all,
  not even a loopback one (the check is on presence, before defaults; docs/shell-findings.md). You can bind
  `::1`, `0.0.0.0`, a LAN address from the phone.
* **Serving.** A `Server(ThreadingMixIn, HTTPServer)` loop on the job's thread (`handle_request` with a 0.25 s
  timeout, so stop and unload are noticed), a thread per connection, HTTP/1.0 one request per connection.
  GET/HEAD only (others 405, `Allow`); no Range (`Accept-Ranges: none`); no body read. The path (query and fragment
  dropped) is percent-decoded once to bytes; a backslash (raw or encoded), a control byte (NUL included), a `.` or
  `..` part are `400`; a part starting with `.` is `404` (dotfiles never served: `.git`, `.env`, `~/.ssh`); a
  target that isn't origin-form (`http://...`, `*`) is `400`. The root is opened once at start (`O_DIRECTORY |
  O_NOFOLLOW`, checked to be the canonical root, `/proc/self/fd`) and kept; each request opens its own descriptor
  of it (`openat(root, ".")`: never a dup, whose shared directory offset made listings at once each get part of the
  entries) and walks from it, one part at a time with `O_NOFOLLOW` relative to the folder's descriptor. **A symlink is never followed (403)**,
  wherever it points (inside the root too: the simplest rule that holds whatever changes on disk meanwhile; a link
  swapped in after start is refused the same). Only folders and regular files (opened `O_NONBLOCK`, so a fifo
  can't hang a thread) are served. A folder URL without `/` redirects (Location built from the decoded parts, so
  `//evil.com` stays a path); a folder serves its `index.html` (a regular file, not a link), else a listing if
  `listing` (HTML, names escaped and percent-encoded; no dotfiles, links, or names with a control character or a
  backslash, which a request couldn't fetch; the names are sorted first and only the 5,000 shown are stat'ed, the
  rest counted), else 404. Hard links inside the root are served like any file (a hard link is the file: no way to
  tell where else it lives).
  Content-Type from `mimetypes` (else `application/octet-stream`), `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer`, Content-Length from `fstat` (bytes past it are never sent; a file that shrank
  ends short).
* **grovy's own folders** (`grovy.own_folders()`: its settings, state and sockets' folders) are never served, to
  anyone, you included: each folder walked (and each folder a listing shows) is compared with them by device and inode
  (404); a root inside one is `invalid`. For anyone but you a root in them or holding them is `denied` before that.
* **The root is a tree**: it is decided as `grovy:tree` ROOT too, at start and at every re-check below, so a deny or
  ask rule on anything inside it (`*(ROOT/sub/**)`) refuses serving the folder above it (`denied`), and such a rule
  added later stops a running server.
* **Limits.** Yours are never counted; an owner other than you may run 4 at once, and all of them together 16
  (`unavailable`), so sessions can't take your servers' place. 32 connections per server (the 33rd gets a 503 at once), a
  request line of 8 KB (414), the stdlib's 100 headers of 64 KB, 10 s to send the request head (a timer shuts the
  socket: a client trickling bytes can't keep a thread), 30 s for any read or write after that: a file is sent 16 KB at a time, each
  write with its own 30 s, so a client that stops reading is cut and one slower than 16 KB per 30 s is cut too; a
  slow one that keeps up with that holds its thread, within the connection cap. Stop closes the
  listening socket and shuts down open connections; the root's descriptor is closed when the last handler leaves
  (never while one could still use its number).
* **Authority while serving.** The starting call is kept in memory; before each request and every 2 s,
  `grovy.authorized(call)` (new in the Api: one `registry.authorize` of the call's caller, command and resources)
  and the root's tree must still allow: when it doesn't, that request is 403 and the server stops `failed` ("no longer allowed"). So
  revoking a session's grant on `http.server.new(ROOT)` takes a server down within a request, as it already did
  its handles.
* Grovy's cookie is per host, not per port: a page served on `localhost:PORT` is same-site with grovy's page on
  `localhost:7333`. It can't read the cookie (HttpOnly) and grovy refuses cross-origin API calls (Origin check,
  JSON preflight), so this is the same exposure as any local dev server; served pages are your files, run in your
  browser as they are.
* Unload (tests' "grovyd stops"): the loop sees `ctx.cancelled()`, closes the port, and the record is left
  `running`; the next start marks it `interrupted`. A socket no job took (stopped while queued) is closed after 11 s.
* On another machine: `--machine pc` serves on pc (its folder, its port); handles come back proxied; `bind` from
  the phone through the hub is still yours (`user` is attested as such).
* The HTTP client is the same plugin's (next section).

### The HTTP client (shell round 2, branch httpclient)

**`plugins/_http_client.py`**, loaded by `plugins/http.py`'s `setup()` (one plugin, so the noun is `http` for
servers and requests alike; a file starting with `_` is never loaded as a plugin of its own), through the plugin
Api only. It is grovyd reaching the network **on a caller's behalf**: from this machine, with its address, past
whatever a session's own sandbox or container allows. So every hop is a grants decision, and the one that reaches
this machine or its networks is closed by default.

* **Commands.** `http.get {url, headers?, redirects = 5, timeout = 30, max_bytes = 16 MB, insecure?}` and
  `http.request.send {url, method = GET, headers?, text? | json? | from?, ...}` answer once the response head is in
  (within the call's 30 s): `{status, reason, url (the last hop), method, address, redirects [{url, status,
  address}], headers {lower-cased name: value; repeats joined with ", ", Set-Cookie one a line}, type, length
  (Known: Content-Length), content ($stream: the body), done ($promise: {bytes} once whole; rejected when cut,
  too big, too slow or revoked), complete}` and, when the whole body came within the call (5 s at most) and is text
  of at most 64 KB, `text` (and `json` for a JSON type). The rest of a bigger body is pumped into `content` by a
  thread of its own (`done` settles then); `content` and `done` live an hour (`TTL`). A request body is read whole
  first (text, `json` with `Content-Type: application/json` unless given, or a stream read on the caller's
  authority, ending within the call), at most 16 MB. `http.download.new {url, to: grovy:path, if_absent = true,
  headers?, redirects, timeout, max_bytes = 4 GB, insecure?}` is a job (noun `download`, prefix `http.download`):
  `{download, state, log, result, cancel, watch}`; record `phase` (queued, connecting, receiving, placing),
  `status`, `final_url`, `address`, `type`, `bytes`, `total` (Known: unknown until the head says, or for good
  without a Content-Length); `.get` (watchable on `http.download:ID`), `.list`, `.cancel`, `.remove`, owner-only
  like every job. Sync vs job: a request is a call (its head within the deadline; its body a stream that outlives
  it); a download is a job (no deadline; the file is placed only when whole).
* **URLs** are a domain type, `http:url`, resolved to one canonical form: scheme and host lower-cased, an IDN host
  in ASCII (IDNA), an IPv6 literal compressed, the default port dropped, no fragment, and the path and query
  percent-encoded **one way** (`normal()`): an unreserved character is never encoded (`%61` is `a`, `%2e` is `.`),
  every other `%XX` upper-cased, a stray `%` encoded (`%25`); then empty segments collapsed (`//` is `/`, as most
  servers read it) and `.`/`..` segments resolved. What is sent is that canonical form, so what the grants matched
  is what the server gets. Grants name it: `http.get(https://api.github.com/**)`. Refused (`invalid`): a scheme
  other than http/https, `user:password@`, a control character, over 8 KB, an IPv6 zone, and paths servers read
  differently: an encoded `/` or `\` (`%2F`, `%5C`, or a literal `\`) anywhere in the path (`..%2f` climbs on
  some servers; an API that names things with `%2F`, such as GitLab's `group%2Fproject`, needs its other form, a
  numeric id), and a segment that isn't literally `.` or `..` but reads as one once decoded, NULs removed and cut at
  its first `;` (`..;/` to Tomcat-style servers, `.%00` to Jetty, `..%3B` to servers that decode first).
  **A deny rule on a URL is best effort; an allow-list is the reliable form**: a server may still read two
  canonical URLs as one resource (case-insensitive paths, its own rewrites), which can step around a deny but never
  into an allow-list's outside.
* **Addresses.** Each hop's host is resolved **once** (getaddrinfo, on a thread bounded by `timeout`) and the
  connection goes to one of the addresses it gave (`Pinned`: `socket.create_connection((ip, port))`, then TLS with
  the host as SNI and as the name the certificate must carry; `Host:` the host): a DNS answer that changes between
  the check and the connection (rebinding) can't move it. Before connecting, that address is authorized as a
  **`grovy:address`** resource `CLASS/IP:PORT` (`grovy.authorize`), CLASS one of `public` (`ipaddress.is_global`,
  not multicast), `loopback` (incl. `0.0.0.0`, `::`), `linklocal` (incl. the cloud metadata `169.254.169.254`),
  `private` (the rest: RFC 1918, ULA, CGNAT, site-local `fec0::/10`, reserved); an IPv6 form of an IPv4 address
  (mapped, IPv4-compatible `::a.b.c.d`, SIIT `::ffff:0:a.b.c.d`, 6to4, NAT64 incl. the local-use `64:ff9b:1::/48`,
  Teredo) is classed by the IPv4 one. **An address of this machine's own interfaces is `loopback`** even when
  public (`is_local()`: a socket can be bound to it; kept 10 s): a service listening on 0.0.0.0 is reached through
  it as through 127.0.0.1 (a machine with `net.ipv4.ip_nonlocal_bind` set classes every public address loopback:
  closed, never a guess). Lookups at once: at most 4 of one caller's (`RESOLVING_OWNER`) and 16 in all
  (`RESOLVING_MAX`; a timed-out lookup keeps its thread until it ends: a silent DNS server holds its slot), more
  `unavailable`; yours aren't counted, so nobody's stuck lookups block yours. An address the grants refuse is skipped, never connected to (a name resolving
  to both a refused and an allowed address uses the allowed one); none left: `denied`, `data {address, decision}`.
  A hop after the first is also authorized as its `http:url` (the first was, by the dispatcher). Redirects: at most
  `redirects` (0: the 3xx is the answer; past it `failed`); 303 (and 301/302 after a POST) become a GET without a
  body; when a hop leaves the origin, **every header of the caller's is dropped but a few safe ones**
  (`CROSS_ORIGIN_KEPT`: Accept, Accept-Language, Accept-Encoding, User-Agent, Content-Type, Content-Language,
  Cache-Control, Pragma): a credential can have any name (`X-Api-Key`, `PRIVATE-TOKEN`).
* **The default for non-public addresses.** `grants.restricted()`: for a `grovy:address` that isn't `public/...`,
  the built-in defaults' allow-all doesn't apply for any caller but the user and `local` (your terminal's programs:
  `grants.ADDRESS_OPEN`). A session, a rule of a session, a plugin acting as itself, another machine's caller
  (`peer:...`, local on its own machine or not) gets `denied` ("a non-public address: the built-in defaults don't
  allow it; a rule in grants.json can"). It is opened by an ordinary allow rule in grants.json (any section:
  every session, one session, one peer), with a resource or a condition:
  `{"allow": ["http.*(loopback/127.0.0.1:8080)", "http.get(private/192.168.1.**)"]}`,
  `{"sessions": {"web": {"allow": [{"rule": "http.*", "when": "c => c.resources.all(r => r.type != \"grovy:address\" || r.value.starts_with(\"loopback/\"))"}]}}}`.
  A session's own grants only narrow, so they can't open it. A rule made by you acts as you (allowed); one made by
  `local` as `local`. Chosen over a default `deny` rule, which an allow can never override (deny > allow), and over
  an `ask`, which can't be answered in the middle of a request (a hop's `ask` is refused, saying so).
* **What that default binds, and what it doesn't.** `local` is a process on the shared socket that can't be tied
  to a session (`registry.Caller`): any process of yours outside a session's pane tree. A session that can run
  programs (`exec`, which sessions keep unless narrowed, or its own shell tools) can start one that is `local`
  (`setsid`, a daemon, the shared socket instead of its own), or simply connect to 127.0.0.1 itself. So the private-network default is **not a
  boundary against a session that can run programs**: such a session has your full power. It binds the callers
  that can't be `local`: a contained session's honest path through grovy (it is refused exec), rules (their
  creator's authority, never `local`'s unless `local` made them), other machines' callers, and plugins acting as
  themselves.
* **What is never sent**: grovy's cookie or token (the client has no cookie jar and never reads them), proxies
  (`*_proxy` in grovyd's environment are ignored: http.client, not urllib), a user agent naming the machine or user
  (`User-Agent: grovy` unless the caller gives one). The caller can't set `Host`, `Content-Length`,
  `Transfer-Encoding`, `Connection` and the other hop-by-hop headers (a `Host` would reach another virtual host on
  an authorized address under a URL the grants never saw); header values are one line of Latin-1, at most 64
  headers. `Accept-Encoding: identity` unless the caller gives its own (sent once, never both): bodies are never
  decompressed.
* **TLS**: `ssl.create_default_context()` (system CAs, hostname check), TLS 1.2 at least. A certificate failure is
  `failed` with `data.tls`, and another address of the same name isn't tried. `insecure` (no verification) is a
  `user_only_args` argument: anyone else giving it true is `denied`.
* **Limits.** `timeout` (0.1-300 s) bounds the lookup, the connection and each read; the head must also come
  within the call's deadline (`unavailable`). `max_bytes`: a Content-Length over it is refused before reading
  (`invalid`); a body without one is cut there (the stream gets that much and fails; `done` rejected `invalid`;
  a download fails and keeps nothing). A body shorter than its Content-Length is `failed` ("cut short"). An answer
  head must be whole within 60 s from the lookup (`HEAD_TIME_MAX`, or 3 × `timeout`) and, for a request, before
  its call's deadline (a head dripped a byte per read timeout would otherwise never end, and a request's thread
  would keep reading after its call gave up): cut, `unavailable`; a head the cut leaves parseable is never used. A
  body that brings fewer than 1 KB (`SLOW_BYTES`) in 60 s (`SLOW_WINDOW`, or `timeout` if longer) is cut
  (`unavailable`, "too slow": a server dripping a byte per read timeout), and one taking over an hour in all (a
  request's: its stream lives that long anyway) or a day (a download's). Bodies being pumped at once: 8 per caller
  other than you, 32 in all (`unavailable`); downloads: the job helper's caps (8 active per owner; 4 running at
  once, at most 2 of them one owner's (`running_owner`), the others queued; **yours never wait** and don't count
  (`user_free`)). Response headers: http.client's (100, 64 KB a line), each kept to 8 KB in the answer. A JSON
  body nested too deep for Python's parser is given as `text` only (no `json`), never an error.
* **Authority while receiving.** The starting call is kept in memory (the job's `context`, the pump's argument);
  a `Guard` thread runs **from the lookup on** (a hop attaches each connection to it, whose socket exists before it
  connects) and checks every 0.25 s whether the job was cancelled, the body is too slow, and every 2 s the caller's
  authority: `grovy.authorized(call)` (the call's own resources) **and** `grovy.authorize(call, held)`, what the
  connected hop was authorized on (its `grovy:address`, and its `http:url` when a redirect led there). When any
  says stop, it shuts the socket down, so a connect, a wait for the head or a read blocked on a silent server
  returns at once (cancel takes effect within a quarter second, not after `timeout`). Revoked (removing the grant
  that opened a loopback address, or denying a redirect's target, counts): `denied` ("no longer allowed"). A
  stream write fails once the caller's authority over `content` goes too (its origin), which also stops the pump.
* **Downloads on disk.** `to` is the file's own path; an existing folder gets the URL's last path segment inside
  it (decoded; refused when empty, a dotfile, over 255 bytes, or not a plain name), which is authorized as a
  `grovy:path` too. The folder is opened from `/` without following links; the body goes to
  `ctx.partial_name(name)` (`.NAME~N.grovy-ID.part`, NAME cut to 110 bytes so it fits NAME_MAX whatever the name's
  script, `O_EXCL|O_NOFOLLOW`), fsynced, then placed: `if_absent` (default) by `link()` (fails if
  anything appeared meanwhile: `conflict`, nothing overwritten) then unlinking the partial name; `if_absent=false`
  by `rename()` over a file (a folder there: `conflict`); then the folder is fsynced. `if_absent` is checked in the
  call too (`conflict` at once) and after the head. A non-2xx answer saves nothing (404/410 `not_found`, 401/403
  `denied`, else `failed`, `data.status`). Cancel, a failure, a revoked grant: the partial file is removed; a
  restart: the job is `interrupted` (bytes unknown) and the journal removes the partial file (jobs.py).
* **Jobs of two kinds in one plugin** (`http.server` and `http.download`): `grovy.jobs` gives one kind
  `data_dir()/jobs.json` and every other kind a folder of its own (`data_dir()/jobs-NOUN/`), since two
  helpers sharing one jobs.json overwrote each other's records and swept each other's journals. Which kind keeps
  `data_dir()` is remembered in `data_dir()/jobs.kind` (the first kind ever made, the one that had it before that
  file existed), so a later change in the order a plugin makes its kinds never moves records. `jobs.new(...,
  context=obj)` hands a live object to `run` as `ctx.context` (in memory only; dropped when the job ends).
* **REPL/CLI.** `http get URL` shows the answer as a record: the short fields aligned, `headers` as `  name: value`
  lines, the body's `text` last (`format: "text"`, a new display hint: render.py shows such a string as a block of
  lines after the record's other fields). `follow $1` prints a big body as it comes; `http get URL | _.json.items`
  pipes a JSON one into twig; `http download new URL ~/Downloads/` saves one.
* Not done: cookies across requests, `Range`/resume, compression, proxies, HTTP/2, client certificates, a CA bundle
  argument, streaming a request body that doesn't fit in memory, net helpers (DNS lookup, TCP reachability).

### Task manager (`plugins/taskmgr.py`)

The processes running in grovy's sessions, as commands, through the plugin Api only. Claude Code's own background
work (its background shells and subagents) stays in `session.get` (`tasks.py`): that list is Claude Code's, this one
the operating system's; a background shell shows in both, each saying what it knows.

* **What it reaches.** A process is a **member of a session's pane tree**: the process of one of this grovyd's session
  panes (every window; `grovy.panes`) or a descendant of it, now. Nothing else on the machine is listed or resolved:
  not grovyd, not its ancestors (the tmux server, when grovyd runs inside it), not a pane's parent (the tmux server),
  and nothing below grovyd should a pane's tree hold it. A process that left the tree (a double fork, `setsid`, a
  daemon reparented to init or a subreaper) is out of reach: honest, since grovy can't tell it from anything else the
  user runs.
* **Identity.** `taskmgr:process` is `SESSION/PID@START`: START is the process's start time as the system gives it
  (an opaque token), so a pid reused by another process never matches an old id (`not_found`, "pid N is another
  process now"). Accepted: the full id, `SESSION/PID`, `PID@START`, a bare `PID` and `self/PID`; resolved to the full
  id of the process there now. A session part naming another session than the one the process is in now is
  `not_found`, start time or not (an id from before a rename too: list again). `in_session`: a call naming a
  process names its session too.
* **`taskmgr.process.list {session?, where?, sort_by?}`** (read, watchable): `[{process, pid, session, parent, name,
  argv, state, cpu, rss, started}]`, by session then pid. `state` is `running | sleeping | waiting | stopped | zombie
  | idle | other`; `cpu` the percent of **one core** used over the time since the previous measurement (over 100 for
  several busy threads); `rss` resident bytes; `started` epoch seconds. `name`, `argv`, `state`, `cpu`, `rss` and
  `started` are Known: `{"$unknown": {reason}}` where the system doesn't say (a zombie's command line, a boot time
  that can't be read), never a guess. `cpu` is over the time since that process's own previous reading (kept per
  process, so a known process is measured over the whole interval between samples); a process not seen before (or
  not for 10 s) gets a second reading of its own, of that process alone, 0.25 s later. The interval runs from
  before the earlier reading's /proc scan to after the later one's, so a long scan never makes a short window over
  it (a single busy thread read over 100% at first): it can only read a little low. `cpu` is unknown
  ("measuring") only where no interval could be measured; a `where` on it needs `??` (otherwise `invalid`, as for
  every list). A command line longer than 256 arguments or 8 KB is cut, ending with `…(cut)`.
* **Command lines are private** (they may hold a token or a password): `argv` is shown only to the user, to the
  process's own session and to a session that started it (a rule: as its creator; `grovy.mine`, the same exemption
  as the defaults' asks), decided per caller after the shared measurement. Anyone else (another session, your
  terminal's `local`, a caller another machine forwards) gets `{"$unknown": {"reason": "another session's command
  line"}}`; `name` (the program's name) stays visible.
* **Values move in steps**: `cpu` in a dead band of 5 points (then whole points), `rss` of 4 MB (then whole MB), so
  a watch says "changed" on a real change (a process appearing or exiting, a value moving a step), not each
  flicker. Watching: the reads depend on `taskmgr`; a sampler measures every 2 s **only while a watch depends on
  it** (`grovy.watched`) and invalidates the key when the list changed; it stops 10 s after the last watch went
  (a call in that time keeps it, so a watch being set up isn't missed). A call reuses a measurement younger than 1 s;
  one that measures anew invalidates the key too when the list changed, so a call between two samples can't take a
  change away from the watchers.
* **`taskmgr.process.get {process}`** (read): one, `not_found` once it has exited.
* **`taskmgr.process.stop {process, force?}`** (destructive): checks again that the id is a pane-tree member with that
  start time, sends SIGTERM, and watches 2 s for it to go; with `force`, SIGKILL if it is still there after 5 s.
  Answers `{process, signals: ["TERM"] | ["TERM", "KILL"], gone}`, `gone` as observed (a zombie counts as gone: it
  has exited), never assumed. Each signal re-checks the start time through a **pidfd** where the system has one, so
  the check and the signal name the same process (without pidfds: one check right before `kill`, the only race left).
  Every pane's own process (the process tmux started in it, each window and split pane) is refused (`invalid`,
  "stop the session instead"). That is the session's Claude when Claude is the pane's process, as grovy starts it;
  with a `GROVY_CLAUDE` wrapper that doesn't exec Claude, the wrapper is the pane's process and Claude, its child,
  can be stopped here like any process. A signal the system refuses (a process of another user, after a `sudo -u`
  say) is `denied`, saying so.
* **Authority.** `other_session="ask_sessions"`: a session stopping another session's process is asked about on the
  phone (the ask lists the process and its session), unless it started that session; its own it stops at once;
  your terminal (`local`) isn't asked, as for `session.stop`. A rule never asks, so a rule of session b can't stop a's
  processes. Grants name either the session (`taskmgr.process.stop(b)`) or the process (`taskmgr.process.stop(self/*)`,
  `taskmgr.*(t1/*)`). Reading is never asked about.
* **Other machines**: `--machine pc` (`machine=`), forwarded like any command; the result's `session` comes back
  `pc:a`, the `process` id stays the peer's own (`a/123@456`), used with `--machine pc` again (a plugin type can't
  say its machine: see "Known limitations"). A command with `other_session` (and any command the hub doesn't have)
  is resolved on the peer first (`peercmds.forward`, `resolve(need=True)`), so the session a process belongs to is a
  hub resource (`pc:a`): the hub's grants on it apply (`taskmgr.process.stop(pc:a)`) and the defaults' ask fires on
  the hub as for `session.stop pc:a` (a hub session is never "the same session" as one on another machine). The
  peer then runs it for `peer:HUB/session:x`, outside every session there (no second ask, as for `session.stop`;
  its grants.json `"peers"` section still decides). A hub without the command can't make that ask: for a caller
  other than you it refuses a command the peer says asks across sessions (`/api/peer/resolve` answers
  `other_session`).
* **It starts no process**; `exec.*` does (below), and the programs it starts are not listed here: a process here
  is a member of a session's pane tree, named SESSION/PID@START with that session's grants (in_session), while an
  exec job is owned by a principal (you, `local`, a session, another machine's caller), outlives its process (its
  record, output and exit status stay) and is stopped with `exec.stop`. Listing both in one place needs taskmgr to
  learn of processes another plugin started (no Api for that today: docs/shell-findings.md, branch exec).
* **System-specific code** is the plugin's HOST section only: `read(pids)` (Linux `/proc`: stat and the boot time),
  `cmdline(pid)` (read for pane-tree members only) and `signal(pid, start, sig)`. Without `/proc` every command answers
  `unavailable`, saying why; tmux not answering is `unavailable` too (never "no sessions").

### Running programs (`plugins/exec.py`)

`exec.new {argv, cwd?, env?, input? | stdin?, merge?, time_limit?}` runs a program on the machine grovyd runs on, as
a job (`grovy.jobs("job", prefix="exec", cancel_verb="stop")`): it answers at once with `{job, state, stdout,
stderr, log, result, cancel, watch}`; `exec.get/list/stop/remove` follow. `argv` is the program and its arguments as
they are, never a shell string (`["sh", "-c", ...]` for one); `argv[0]` is looked up on grovyd's `PATH` (with `env`'s
`PATH`), or is a path (relative: from `cwd`), and is run by its canonical path (`program` in the record).

* **Full power.** A program can do anything you can, as you, so nothing grovy decides about its caller binds it:
  an exec-capable caller has your full power. In particular the private-network block on `http.get` (it can run
  `curl`), env.py's hiding of secret-looking values (it can run `printenv`), a session's own grants and the asks for
  a session acting on another one are **not boundaries** against it: the program is grovyd's child, outside every
  pane, so one that unsets the `GROVY_SESSION`/`GROVY_SOCK` it is given (or opens grovy's shared socket) is `local`
  to grovy (identity.py: outside a pane proves nothing, but nothing on grovy's side tells it from your terminal).
  So exec.new is defined `full_power=True` (`registry.Command.full_power`, `grants.FULL_POWER`), which holds it to
  more than the grants say (`Registry.decide`, after the grants allowed it):
  - **another machine's callers** (`peer:*`: a hub's `local`, plugins, rules, sessions) are refused, like
    `NOT_FORWARDED` and whatever this machine's `"peers"` section says (a program there could call `rule.new`,
    `session.new`, `prompt.send` as pc's `local`, read pc's `$STATE/token`, and env.py promises never to hand secrets
    to another machine); the hub refuses before forwarding (peercmds.forward) when it has the command itself (one
    it doesn't load, `cmd` None there, is forwarded and the peer refuses it). You, forwarded by a hub, may.
  - **a session you narrowed** (grants of its own: a `grants.json` `"sessions"` section under any of its names, or
    grants it was started with, which a session started by a narrowed one inherits) is refused unless those own
    grants name it in an allow rule: `exec.new` or `exec.*`, not `*` or `*.new` (`grants.names_noun`/`explicit`).
    Only grants **you** gave count: a layer a session wrote for a child it started (session.new `grants`, tagged
    `by_session` there, whatever the session sent) narrows the child but never allows it, so a narrowed session
    can't hand a child what it hasn't, and a child an unnarrowed session narrowed has no exec (`grants.own_sets`).
    Layers written before this tag existed count as yours. Unreadable sessions.json: treated as narrowed (refused).
    An unnarrowed session keeps exec by default. A restart keeps the entry's other fields (`aliases` above all:
    sessions.start_session), so a `grants.json` section under a renamed session's old name keeps applying.
  - **a rule a session made** gets `ask` (and since a rule never asks, a refusal saying it needs a grant) unless an
    allow rule of grants.json (top level or that session's section) names exec.new; a session's own grants never
    do. A rule of yours or of `local` is unaffected.
  - **Narrowing is policy, not containment.** It decides what grovy's commands do for a session; a narrowed session
    still has Claude's own tools (Bash, unless Claude's permissions stop it) and whatever grovy commands its grants
    leave (`files.*` can write `~/.bashrc`). Only a container keeps a session from your power.
* **Contained.** Also refused (data `contained: true`), saying why, is a caller that may run inside a container
  (`registry.contained`, `Api.contained`): the program would run here, outside it. A session whose sessions.json
  entry names a `launcher` (branch `tup`), one not in sessions.json, one being (re)started (`starting`: its entry is
  rewritten only after tmux runs it, so the old one is marked first and isn't read as what the new process runs in;
  a mark a dead start left, older than `sessions.STARTING_STALE` with no tmux session of that name, is cleared by
  the daemon's reconcile),
  one started by a contained session or by one grovy can't look up any more (`starter`, followed back; session.new
  records the starter's own answer in `starter.contained`, so it holds once the starter is gone), every session
  while grovyd's own environment has `GROVY_CLAUDE` (a wrapper grovy can't see into; a wrapper given to some
  sessions some other way isn't seen), another machine's session, and a rule whose creator is any of these. You,
  `local` and a plugin are never contained: a program a contained session somehow started outside its container
  would be `local` too, which nothing tells from your terminal (limitation).
* **What the grants see.** `cwd` is a `grovy:path` (canonical; grovy's own folders refused for anyone but you,
  protect.py); without one, the caller's folder (else home) is checked the same way (`Api.authorize`), and so is
  the program's canonical path: a deny of `exec.new(/usr/bin/rm)` refuses that program, of `exec.new(DIR)` that folder.
  A convenience, not a boundary: a copy of the program elsewhere, `sh -c`, `env rm`, an interpreter get round it,
  and the arguments are never looked at. To keep a session from running programs, deny (or don't allow) `exec.new`.
  A `stdin` stream is read on the caller's authority (probed at the start: one it can't read is refused then).
* **The process.** Its own session and process group (`setsid`: no terminal, never grovyd's Ctrl-C), descriptors
  closed, stdin `/dev/null`, `input` (text, 1 MB) or a stream read as it grows. Environment: `Api.environ(caller)`:
  grovyd's, without `GROVY_SESSION`/`GROVY_SOCK`/`TMUX_PANE`, and for a session its own `GROVY_SESSION` and
  `GROVY_SOCK`, so that what the program asks grovy through them it asks as that session: advisory only (see Full
  power: it can unset them and be `local`); `env` adds to it (64 variables; `GROVY_*`/`CCS_*` only by you). The record shows `env`'s
  names, never its values.
* **End.** `done` once the program exited, whatever its status: `exit_code`, or `signal` (TERM, KILL, SEGV...) when
  a signal ended it. `exec.stop` sends SIGTERM to the group and SIGKILL `STOP_GRACE` (5 s) later if the program is
  still there (`force`: SIGKILL at once): `cancelled`. `time_limit` does the same and fails it (`timed_out`). When
  the program exits, what it left in its group gets SIGTERM, then SIGKILL 2 s later (`left` counts them): a job's
  processes end with it. What left the group (its own setsid, a daemon) isn't followed.
* **Output.** stdout and stderr are open streams (merge: one), read by one thread without blocking the program:
  past what a stream keeps (`objects.STREAM_MAX`, 100 MB in all, the last 16 MB readable while it is open; a
  caller other than you: 256 MB of streams in all) the output is still read and counted (`stdout_bytes`) but
  dropped (`dropped`, `output_error`), and the stream ends failed saying how much went. `exec.remove` removes them.
  The history (`kept`: 100 records an owner): a new() past it drops the oldest finished records once it is sure to go
  ahead (never for a call then refused), and their streams, cell and promise aren't removed under a reader: their TTL
  is cut to `jobs.EVICTED_TTL` (an hour, `objects.linger`), and a lingering stream no longer counts against its
  owner's share (500 streams, its disk bytes; `lingering` in its meta, kept across a restart), only the global caps.
* **grovyd going.** Stopping on purpose (SIGTERM, Ctrl-C): serve()'s cleanup runs `Plugins.stop()`: every Api is
  closed (so no job records an ending: the next start says `interrupted`), then the plugins' `stop` handlers run
  (exec's: TERM to every group, KILL 1.5 s later; `STOP_TIMEOUT` 3 s for all). A crash, a kill, SIGHUP (`tmux
  respawn-pane -k`) or an in-place restart (exec: children survive it) can't: the job recorded its group (pid,
  start time, boot id) on disk right after starting it (`progress_now`), and the next start's `on_interrupted`
  kills that group (TERM, then KILL 1 s later) if it is still the one: same boot, and the process at that pid
  started at the recorded time or is gone while the group lives (a pid can't be reused while its group exists).
  `stopped_at_start` says how many. At load (inside setup()'s 10 s) it only sends SIGTERM; one thread started after
  the Jobs helper loaded waits `LEFT_GRACE` once for all groups, then SIGKILLs and reaps what is left (each group
  checked again first: its leader's start time the recorded one, or gone while the group lives), so any number of
  groups ignoring TERM never fails the plugin's setup. Left: a crash between the start and that write (milliseconds) orphans it.
* **Another machine.** `--machine pc` / `@pc` runs it on pc like any command: pc's grants decide (its `"peers"`
  section for the hub's callers), handles come back proxied. Only you may (Full power): the hub's sessions, rules,
  plugins and `local` are refused, whatever pc's grants say.
* **Frontends.** The CLI takes the rest of the line as `argv` (`grovy exec new --cwd /tmp ls -l --color`): a
  command defined with `rest=True` (`Command.rest`, exec.new only) has its last positional list take every word from
  where it starts, options included; one word that is a JSON list is that list, as before. grovy's own options
  (`--machine`, `--wait`, `--json`, `--timeout`, the REPL's `--yes`) are read only before that rest
  (`cmdcli.split_rest`: the CLI's dispatch looks the command up here first when `--machine` is given, the REPL
  describes it first), so `exec new ssh --machine x` keeps them. Any other last positional list (git.link.get's
  `names`, archive.new's `from`) takes the words left but still reads options wherever they are. `--wait` on a result with output streams follows them live
  and exits with the program's status (`cmdclient.foreground`, `exit_status`: the code, 128+N for signal N, 124 for
  a time limit); Ctrl-C runs its `cancel` Callable once, a second stops following. On a terminal, control
  characters (escape sequences included) are shown as `?`, never obeyed. The REPL's `!PROG ARGS` (when `PROG` isn't
  one of its names, a keyword or a twig function called with `(`; `!./x`, `!/bin/x` too) is exec.new in its folder,
  in the foreground, with `< EXPR` (stdin: a stream handle, id or a record with content/stdout; anything else as
  text), `2>&1` and a last `&` (background: the job is `$N`).
* **Host-specific code**: Linux `/proc` (start times, group members, boot id), `killpg`, `setsid`. Elsewhere exec
  still runs programs; the restart cleanup only acts where `/proc` and a boot id can be read.

### The rest (phase 7c)

What the older HTTP routes do, as commands (`grovylib/routecmds.py`, defined by `corecmds.build`), each wrapping the
Store method (or helper) its route calls; the routes stay. **Yours alone** (`user_only`, so never a session, a
`local` caller, a plugin or a rule, whatever grants.json says) is what is a consent or a decision of yours:

| command | what | who |
|---|---|---|
| `prompt.send {session, text, force?}` | type a message (queued until a hook says idle); one a session sends carries `from` ("session t1"), shown on the phone with it while queued | anyone the grants allow (another session's: asks first by default); `force` ("type anyway") yours alone: `user_only_args` refuses it for anyone else before any grant or ask (`prompt.force` is in `grants.NEVER`), and the consent is gone once the call returns (`enqueue` resets it) |
| `prompt.cancel {prompt}`, `prompt.side.send {session, question}` | take back a queued message (`grovy:prompt`, which names its session too: `DomainType.also`); a side question (/btw) | anyone; another session's asks first by default |
| `session.new {name, path, ask, resume, fork, model, args, grants}` | start a session | `path` is a `grovy:path` (`~`, relative to the CLI's folder, `..` and symlinks resolved before grants, a `when` condition or an ask see it; the session starts in exactly that folder; a grant names it by its absolute path, `session.new(/home/me/dev/**)`). Anyone; from the phone only a folder Claude trusts (it can't answer the trust question). Anyone else never hands on more than it has: a folder Claude trusts or inside its own (the folder grovy started the session in, sessions.json, never the cwd its hooks report since; a rule's creator's; a local caller's cwd; never `/` or your home folder as that base); of claude's `args` only `--model` and `--effort` (`CLAUDE_ARGS_OK`; a permission mode, `--settings`, `--add-dir`, `--resume`, ... are the phone's); no `resume`/`fork`; `grants` only ask/deny (allow only with `"defaults": false`); never a name grants.json has a `sessions` section for (`section_free`; refused too when grants.json can't be read); and the new session carries, as narrowing layers, its starter's own grants, grants.json's sections for the starter (under all its names), and a reused name's. The name of a stopped session is reused as `grovy new` always did (`Store.create(reuse=)`; the phone's still refuses it), but by anyone else only when its remembered claude flags are ones anyone may give (`stored_args_ok`: `CLAUDE_ARGS_OK` and `--permission-mode default`) and no issue, pin or rule hangs on it |
| `session.restart {session, force?}` | ⋯ → Update session; `conflict` "not now: ..." while something would be cut off | anyone (another session's asks first by default); `force` is your second tap on the phone only (`user_only_args`) |
| `session.cancel {session}` | Interrupt (Esc): `cancel` is the approved verb nearest "interrupt" (what is cancelled is the current turn; the session runs on) | anyone |
| `session.resume {session, fresh?}` | gains `fresh` (a new conversation, `grovy resume --fresh`) | anyone, but a session remembered with claude flags only you give (`stored_args_ok`) is resumed by you only |
| `session.rename` | (phase 1) | anyone else never into a name grants.json has a section for (the older socket `rename` too) |
| `session.history.get`, `permission.list` (read) | older events / search; waiting requests | the full view (you, the session itself), as `session.get`: another caller is refused the history and sees no permission of another session's |
| `permission.answer {permission, decision, answers?}` | answer a permission or question | yours alone (and `grants.NEVER`) |
| `model.get/set`, `theme.get/set`, `extension.list/set` | ⚙ settings | reads anyone; sets yours alone (an extension may be what shows you an ask) |
| `project.list`, `project.conversation.list`, `project.new/start/remove` | trusted folders; past conversations; New project | the list anyone; the rest yours alone (`start` answers the trust question; `new` gives the token the others need) |
| `issue.get`, `issue.new/finish/set/remove` | an issue's status; New issue, Finish (fast-forward your branch to the commit you reviewed), rebase (`issue.set {rebase: true}`: no approved verb fits), Discard | status you and the issue's own session; the rest yours alone (git runs in grovyd with the repository's hooks, outside Claude Code's prompts) |
| `grovy.report.new`, `grovy.restart`, `grovy.update.get {check?}`, `login.get` | Report; Restart grovy (`store.restart_daemon`, set by `serve`); update status (`check`: ask GitHub now, the phone's only); the login token (`store.login_token`) | yours alone, but `grovy.update.get` without `check` |

**The older CLI verbs** (`cli._command`): `grovy kill/resume/rename/forget/new` send `session.stop/resume/rename/remove/
new` over the socket (the session's own inside a session), so grants and who is calling apply as for `grovy session
stop`. They act directly (tmux, sessions.json, as before) only when nothing listens on grovyd's socket
(`FileNotFoundError`/`ConnectionRefusedError`) **and** no grovyd runs (`$STATE/grovyd.pid`, written by `serve` and
removed when it stops, as its socket is, only while each is still its own: `grovyd.unlink_own` checks the pid in the
file and that nothing listens on the socket, so a daemon slow to stop never removes a new one's, names no live `serve` process: found through the state folder itself, so another spelling of
its path, which moves a long path's socket, can't pass for "down"), or when grovyd is older than the command
(`not_found` "no command", or an answer from before commands; a grovyd from before the pidfile can't be told apart
from none). A grovyd still running code from before commands (after an update, before its restart) closes on a
`cmd` without a word, having done nothing: when a connection closes unanswered, the verb asks `status` once, and a
reply without `start_env` (which such a grovyd doesn't send) means that older daemon, so the verb acts as it always
did (`rename` through the older socket message). A refusal, a timeout, a connection closed without an answer (it may have run: never twice) or any other
error is said and nothing is done, but for `grovy kill`: when grovyd gives no answer in 30 s and then none to a
quick `status` either (wedged, not merely slow: an ask on the phone keeps `status` answering), it kills directly,
with a note. `grovy new/resume` through grovyd start Claude with
grovyd's environment, so they first compare which `claude` (GROVY_CLAUDE, PATH), GROVY_WIDGETS and GROVY_HOME with
grovyd's (`status` → `start_env`; paths compared as the files they name, so a symlinked claude or `~` is the same)
and refuse, saying which, when they differ. A different `PYTHONPATH` (grovy's own folder aside) or
`GROVY_PERMISSION_TIMEOUT` is only noted: neither is ever taken from the caller (a `PYTHONPATH` chooses the code the
new session's hooks run, and those answer its permissions), so set them where grovyd starts, or start the session
with grovyd stopped. Their output is
as before (`killed NAME`, `resumed ...`, `renamed A -> B`, `forget` silent off a terminal, `started NAME ...`);
`grovy ls` is unchanged (it reads `status`, plain columns byte for byte). `grovy new` sends the folder made absolute
where it ran; `grovy forget` now refuses an issue's session, as the phone does. With grovyd up, `grovy new` from a
terminal gives claude only `--model`/`--effort` (other flags: start it from the phone, or with grovyd stopped).
Each refusal of `session.new`/`resume` to a terminal (a `local` caller, not a session or a rule) ends with how to do
it instead (`routecmds.terminal_how`): an untrusted folder, cd into it and run `grovy new NAME .` there (or accept
Claude's trust once); flags only you give, the phone or grovyd stopped; a stopped name with such flags, another name
or `grovy forget` first. `grovy ls` whose `status` grovyd refuses (grants) shows tmux's view (`running?`), says why,
and exits 1.

`grovy kill/forget/resume/rename/new MACHINE:NAME` (and a plain name only another machine has) go the same way when
grovyd answers: `session.stop/remove/resume/rename {"session": "pc:NAME"}` and `session.new` with `machine`, so the
hub's grants and `NOT_FORWARDED` apply (from a terminal `resume`, `rename` and `new` there are refused: the phone, or
`grovy shell pc` and the verb in that machine's own terminal). Only with grovyd down does the CLI go to the peer
itself with the key in peers.json (it can read that file anyway). `attach` and `logs` have no command: they always
go straight there, and are refused inside a grovy session (`$GROVY_SESSION`), as is any `trunk:NAME` verb (over ssh
it would run on the trunk as your terminal there, past this machine's grants).

**Rolling back to a grovy from before commands** (main before v2): its `sessions.start_session` writes a session's
registry entry anew without `grants`, so resuming a session there drops the session's own `--allow/--ask/--deny/
--strict` (and the layers a session-started session carries), and it keeps none after coming back. Check
`sessions.json` (or start such sessions again) after a rollback.

A session named `self`: from the phone (no session of its own) `self` names it literally when it exists.

**Interactive forms** (phase 4's `grovy.interactive`), so the palette's entry opens where the values are: `git.push`
and `git.pull` open the Git sheet (its Push / Pull buttons ask, then send the head and target it shows),
`github.pr.merge` / `draft.send` / `review.start` the pull request's pane (scrolled to the merge or review box;
without a number, the session's pull requests or the inbox), `worktrees.remove` its confirmation (which runs `check`
and sends the `confirm`/`seen` it showed), `issue.finish/set/remove` the Finish issue sheet, `issue.new` New issue,
`project.*` New project.

**Live cards** stay as they are (see "The page layer"): moving them onto watches still needs a page-side watch
multiplexer.

### Archives (`plugins/archive.py`)

Built-in, through the plugin Api only. Jobs from the shared helper (one `grovy.jobs("job", prefix="archive.job")`
for both kinds: a plugin's jobs all live in one `jobs.json`, so two helpers in one plugin would overwrite each other's;
the record's `op` says `new` or `open`). Commands: `archive.new {path, from: [grovy:path], format?, if_absent = true}`
and `archive.open {path, to, on_conflict = fail|skip|replace, max_bytes, max_entries}` (both `handles`: they need a
grant that allows), `archive.list {path, where?, limit?, after?}` (read, synchronous), `archive.job.get` (watchable
on `archive.job:ID`), `.list`, `.cancel`, `.remove`, domain type `archive:job` (the caller's own; you: all).
* **Formats.** tar, tar.gz, tar.bz2, tar.xz, zip, and one file gz / bz2 / xz. `archive.new` takes the format from
  the path's extension (or `format`); reading, it comes from the file's first bytes, never its name: zip magic,
  gzip / bzip2 / xz magic and then whether the first 512 decompressed bytes are a tar header (checksum), else one
  compressed file (extracted as the archive's name without its last extension, `.out` added if it has none); a plain
  tar by `ustar` or its header checksum; a zip with something before it (self-extracting) by its end record. No zstd
  (not in the standard library before Python 3.14).
* **Listing** reads the archive in order and gives `{format, items, next}`: each entry's `name`, `type`
  (`file|dir|link|hardlink|other`), `size`, `mtime`, `mode`, `target`, and `refused` (why `archive.open` would refuse
  it: the same check). A page ends at `limit` or 3 s before the call's deadline; `next` is an entry index, and the
  next page reads the archive again from its start (a compressed tar can't be sought): listing a huge `.tar.gz`
  costs a pass per page. One that can't even reach `after` in a call is `unavailable`, saying so. A zip's whole
  central directory is parsed for any page (zipfile has no other way), so `archive.list` refuses a zip of more than
  200,000 entries (counted first, as for extraction below): a page costs at most ~100 MB of memory for a moment. It
  depends on
  `archive:PATH`, which `archive.new` invalidates when it places an archive there (a change made otherwise isn't
  seen by a watch).
* **Extraction is safe for any archive** (tarfile's `data` filter, stricter). Per entry (refused entries are skipped,
  logged and counted `failed`; the rest go on and the job ends `failed`, saying how many): names absolute, with a
  `..` part, a NUL, over 128 parts or 4096 bytes; devices, fifos and other kinds; symlinks with an absolute target or
  one that, resolved lexically from the link's folder, leaves the tree, and, once everything is out, every link made
  is resolved like `realpath` inside the staging folder (links through links: `d -> .` then `e -> d/..`) and one
  leading outside is removed and refused, as is one needing more than 40 links followed (the kernel's own limit:
  `realpath` has none, so a chain of N links cost N²/2 lookups, 50 s for 4000); hard links must name a regular file extracted before them, whose bytes are
  **copied** (never a link to anything). Every folder is opened from the staging folder one component at a time with
  `O_NOFOLLOW`: a link (even a legitimate one in the archive) or a file where a folder goes fails that entry, so
  nothing is ever written through a link. Modes: setuid/setgid/sticky and group/other write dropped, a file always
  `rw` for you and executable by others only if by you; folders get the umask's default (always `rwx` for you);
  owners never set; folder mtimes not restored. A name given twice: the later one wins (as tar), never over a folder.
* **Bombs** (the archive refused, nothing placed): more than `max_entries` entries (default 200,000), or more than
  `max_entries` files, folders and links **made** (a name 128 parts deep makes up to 127 folders: each counts; a
  3 KB tar.gz of deep names made 25,000 folders before this); more than `max_bytes` (default 8 GiB) counted as the
  real decompressed bytes written (never the declared sizes) plus 4 KiB for each file, folder and link made (what
  one costs the disk at least); more than 1 MB of tar headers between two entries (pax and GNU long-name headers are
  read into memory by tarfile: a counting reader under tarfile fails the read past it; every entry's data is read
  through by the plugin itself, a member of a kind tarfile doesn't know included, so what tarfile reads between
  entries is only headers); and the disk keeping less than 1 GiB or 10,000 inodes free (inodes only where the file
  system counts them; checked at the start, then every 64 MB counted or 4096 things made). A zip: its central
  directory is read whole into memory by zipfile, which makes an object per record (~10x the directory's size), so
  before zipfile reads it the directory's size (at most 16 MB) is taken from the end record and its records are
  **counted** by walking their headers (never the end record's count alone: a zip whose end says 1 entry held
  1.3 million), and more than `max_entries` is refused. The caps are arguments: whoever extracts decides; the
  defaults stop an archive from a session or a download filling the disk or the daemon's memory unawares. Memory
  apart from zipfile's is bounded by what one entry needs: nothing is kept per file or folder made (hard links,
  links leading out and folder modes are found by walking the staging tree from descriptors); the folders down to
  the last entry's stay open (at most 128), so a deep tree isn't walked from its top for each entry. Folders are
  fsynced on the same pool as files.
* **All or nothing, then placed.** Everything is extracted into a staging folder named by the job helper
  (`.NAME~N.grovy-ID.part`, in `to`'s parent when `to` doesn't exist, inside `to` when it does: the same file system
  either way), each file fsynced (16 threads, at most 64 waiting), each folder fsynced. Then a new `to` is the
  staging folder renamed into place (`renameat2(RENAME_NOREPLACE)`: something that appeared meanwhile is a
  `conflict`, nothing placed); an existing `to` is merged: `fail` first walks the whole staged tree against `to` and
  places nothing if anything is in the way (a file or link where a file goes, anything but a real folder where a
  folder goes); then each staged name is renamed into place never replacing (a whole new subfolder in one rename),
  existing real folders are walked into (a bind mount of grovy's own folders, by device and inode, is a failed
  entry, and `fail`'s check doesn't look into it either: else its conflicts would tell what is inside), each fsynced
  and closed when its own merge ends (one descriptor per level, never one per folder merged), `skip` leaves what is
  there, `replace` renames a file over a file or link, never a folder. A damaged archive (any read error), a cap,
  an fsync error, cancel, or grovyd stopping while extracting: the staging folder is removed (`shutil.rmtree`,
  fd-based: never follows a link) and nothing is placed. After a restart the job is `interrupted` and its staging
  folder goes (the plugin's `cleanup` removes folders too: the helper's default removes only files and links).
  **Placing is never cancelled**: it is renames (quick), and stopping half-way would leave half of it; a cancel
  that comes then is too late and the job ends as placing does. Only grovyd dying mid-merge can leave part of a merge
  placed. With `fail`, something that appears in `to` after the check (another writer racing it) is left as it is:
  that entry is `conflicted`, the rest is placed, and the job ends `conflict`, saying so.
* **Who.** `path` and `to` are `grovy:path` (grants see each, canonical; grovy's own folders refused but for you); `to`
  is also decided as `grovy:tree` (a deny or ask on anything below it refuses the extraction, as for a copy), and so
  is each folder in `from`. A merge that meets grovy's own folders through a bind mount fails that entry.
* **Limitation: a link already in `to`.** Links are checked inside the staging folder, where what `to` already holds
  isn't. Merging into a `to` that holds a link `L -> /elsewhere`, an extracted link `y -> L/z` (inside, as far as the
  archive goes) ends up pointing outside `to` through it. Nothing is ever written through either link (every write
  is from descriptors, `O_NOFOLLOW`; a staged `L/...` meets the link and fails); only a reader that later follows `y`
  lands outside, as it would through `L` itself.
* **Making.** The sources (each stored under its own name, a folder with everything in it; two with the same name
  are `invalid`, as is an archive inside a source) are counted first (total, for progress), then walked like a
  transfer (folder descriptors, no link followed: links stored as links; fifos, devices: failed entries; a file
  opened `O_NONBLOCK | O_NOFOLLOW` and checked to be the file its lstat saw). The archive is written to its partial
  name beside `path`, fsynced, and placed: hard-linked into place (`if_absent`: never over something that appeared,
  `conflict`) or renamed over (`if_absent: false`; a folder there is a `conflict`). A tar header says a file's size
  first: a file that shrinks while read is padded with zeros, one that grows is cut, and either (or a new mtime) is
  logged as `changed` and listed (`changed_files`); like a failed entry, the archive is placed and the job ends
  `failed`, saying so. Zip: names that aren't UTF-8 are failed entries; mtimes before 1980 are 1980; zip64 past 2 GB.

### Environment and programs (`plugins/env.py`)

Read commands about **grovyd's own environment** (the service's: what it runs programs and hooks with, not a
terminal's or a session's). `env.get` → `{host, user, uid, gid, home, shell, os {system, release, version, machine,
distro}, python, path [{dir, exists, refused?}], time {now, zone, utc_offset}}` (`time` is volatile: a watch fires on
a real change only); `env.var.list {where?, sort_by?}` / `env.var.get {name}` → `{name, value, hidden}`;
`env.program.get {name}` (which -a: `{path, canonical, matches}`, the first match runs; `not_found` if none; a name
with `/` is `invalid`) and `env.program.list` (every program on PATH by name, the one it runs). Another machine's:
`--machine pc`, so its clock, time zone and programs can be asked from anywhere (a frontend's `now` is its own).
* **Secret values.** Variables often hold tokens. Only the user sees every value; anyone else (sessions, `local`
  programs, rules, forwarded callers) sees every name and the value only of names in `PLAIN` (PATH, HOME, LANG,
  `LC_*`, TERM, XDG folders, EDITOR...), the rest `hidden: true, value: null`. A local program running as you can
  read `/proc/PID/environ` itself; grovy just never becomes the channel for a secret to a session (one in a
  container can't read /proc) or another machine. Grants can deny the commands, never widen what is shown.
* PATH entries that are empty or relative (relative to grovyd's folder, never what a caller means) are shown,
  `refused`, never searched; folders in grovy's own folders are not looked into for anyone but you. A program is a
  regular file you may execute (links followed, `canonical` resolves them).
* All five depend on the key `env`, which nothing invalidates: grovyd's environment doesn't change while it runs, but
  a program installed later is seen by the next call, not by a watch.

### Commands on other machines (phase 7a)

`grovylib/peercmds.py`; the plan is `commands.md` §8. Only with peers (peers.json): without it nothing changes, and a
`machine` is `not_found`.

* **Routing.** A call whose `grovy:session` / `grovy:page` arguments (wherever the command's schema puts them:
  properties, items, tagged `oneOf`) are `pc:...` runs on pc: the hub sends `POST /api/peer/cmd/NAME` with the prefix
  taken off. A command without such an argument takes **`machine`**, beside its arguments, never inside them (no
  schema can collide with it): HTTP `?machine=pc` (`/api/cmd/NAME`, `/api/cmd`, `/api/cmd-complete`, `/api/watch`),
  socket `"machine"` (`cmd`, `watch`, `complete`), CLI `--machine pc` (`grovy NOUN VERB`, `call`, `help`, `watch`),
  Python `grovy.call(..., machine=)` / `grovy.watch(..., machine=)` (an argument named `machine` goes in `args`), a
  watch spec's `cmd` part `"machine"`, page `grovy.call(name, args, {machine})`. With `machine`, an unprefixed value
  means that machine's. A call naming two machines (two prefixes, a prefix and an unprefixed name or `self`, a prefix
  that isn't `machine`) is `invalid`, before anything is sent; a machine not in peers.json `not_found`; one that
  doesn't answer `unavailable` (its reason). `session.set` (`PEER_OK`) is never routed by its argument (the pin is the
  hub's). The hub needs to know a command to route by its arguments; with `machine` it forwards any name (a plugin
  only the peer has).
* **The result** comes back with `pc:` put back where it names something there: `session`, `was`, `page` (an id),
  `prompt.cancel`'s `prompt` (an event's `data.prompt` is what was typed: untouched), a page record's `id` (a dict with `session` and an id), `pages`' keys, a session summary's `name` (in `session`, and
  `session.list`'s items, which also get `machine`). Nothing else is touched: a result is data, untrusted like any.
  A peer's error keeps its code, its message gets `pc: ` in front (control characters removed), its data as sent.
* **Authority, both sides, never amplified.** The hub decides first, as for any call: user-only and `NEVER` refused
  for anyone but the user (`NEVER` by name, even a command the hub doesn't know), then its grants: first on the
  values as typed (a deny there refuses at once), then on what they really name there: for anyone but the user the
  hub first asks the peer (`POST /api/peer/resolve/NAME`, `Registry.resolve`: nothing runs) for each argument's
  canonical value and the names a grant may match it by, so `page.remove(pc:a/*)` also covers `pc:<page id>` and
  `session.get(pc:a)` an old name `pc:old` a renamed session still answers to (`Call.grant_names`). A `machine` call
  names `("grovy:machine", "pc")`, so `*(pc)` matches; so does one routed there by a hub handle (`stream.get(pc)`
binds it). It is added only when no other argument names that machine already (`pc:a`): else an allow-list
`session.get(pc:*)` with the defaults off would see a bare `pc` beside it and deny the very sessions it allows. An ask goes to this phone (a command that makes a handle needs
  allow). (Between the resolve and the call the name could move: the peer resolves again when it runs.) Then it sends
  `X-Grovy-Principal`: `user`, or `HUB/PRINCIPAL` (`peercmds.header_for`: HUB is the hub's short host name;
  `session:abc`, `local`, `plugin:git`, and a rule as `rule:ID@CREATOR`, its creator's id, so it can't hide who made
  it). Only the hub holds the peer's token, so the peer believes it. The peer
  (`peercmds.caller_from_header`; a missing or malformed header is 400) runs `user` as the user and anything else as
  the principal `peer:HUB/PRINCIPAL`, never its user: grants.json's top-level rules (a session's defaults) plus its
  `"peers"` section for `HUB` and then for `HUB/PRINCIPAL` (`"defaults": false` drops the allow-all as anywhere); a
  rule (`rule:ID@CREATOR`) is decided twice, with its own sections and with its creator's (`HUB/CREATOR`), the
  stricter winning; never a user-only or `NEVER` command, nor what would act later on its behalf
  (`grants.NOT_FORWARDED`: `rule.new`, `rule.set`, `session.new/resume/restart/rename`, `prompt.send`, `prompt.side.send`); never an ask (`registry._clear`: the phone the caller watches
  isn't the peer's), so `ask` is `denied` there. So that you're never asked for what the peer then refuses (the
  defaults' cross-session asks, `session.cancel`/`prompt.cancel` on another session, apply there too: a forwarded
  caller is in no session there), `/api/peer/resolve` also answers the peer's own `decision` for the caller, and a
  call the hub would ask about is `denied` upfront unless the peer allows it (asked for that decision alone when
  nothing in the call names something there); the hub also checks `user_only_args` first, as `registry.call`; no `self`; `session.get` gives it the limited view. A call a hub
  forwarded is never forwarded on (`denied`), nor one made on such a caller's authority (`peercmds.forwarded` follows
  a rule's creator). **Fail closed against an older peer**: every forwarded call, the user's included,
  goes to the new `/api/peer/...` routes, never to `/api/cmd`: a grovyd from before this answers them 404, so a
  session's call can't run there as the user (the hub's token is the user's). That 404 is `not_found` with
  `data: {machine, older: true}`, which the page takes as "use the older route". A grovyd that takes forwarded calls
  says so in its `GET /api/cmd` (`forwarding: 1`); the hub's `/api/cmd?machine=pc` refuses a peer's list without it
  (an older one, with `/api/cmd` but no `/api/peer/...`) and adds `machine` to one it passes on.
* **Waiting.** One deadline for the whole forwarded call (`peercmds.deadline`): what the caller said it waits (a
  socket `cmd`'s timeout, less a second), else 20 s. The resolve, an ask on the phone and the call itself each get
  what is left of it (the call plus a `wait` the command was given); with nothing left before the call is sent it is
  `unavailable` (nothing ran). A peer that can't be reached is `unavailable` (nothing ran); one that took the
  call but didn't answer in time is `failed`, "it may have run on pc; check before trying again" (never a retry). A call whose arguments are over the 256 KB a peer reads (`peercmds.BODY_MAX`, `grovyd.MAX_BODY`) is refused on the hub as `invalid`, never sent (it would read as "it may have run").
* **Watches.** A watch on another machine (its arguments, `machine`, or a hub handle of a peer's) is a
  `peercmds.RemoteSub`: the hub checks it like a call (a read command, no `wait`, grants allowing it: a watch never
  asks), counts it against the caller's caps here (`objects.count_part`, the same keys as a local watch: 32 per
  session, the phone's per client address), then holds one `GET /api/peer/watch` stream from the peer per watcher
  (as the attested principal; the peer counts a hub's streams apart from its browsers: at most `HUB_WATCHES` 256 in
  all, the last `HUB_USER_RESERVE` 32 only for the user's, and `HUB_PER_CALLER` 64 a forwarded caller, whose own
  oldest end first, a rule's counted as its creator's (`rule:ID@CREATOR` keys on CREATOR, so rules can't multiply a
  session's share); when the pool is full a new one is refused, so no caller ends another's). Each
  "changed" is passed on with the result rewritten as above, the latest only when the reader is behind, and the hub
  re-checks the caller before every message (a grant taken away ends it with `denied`). When the link drops it says so
  once (`{"error": unavailable}`), reconnects (1 s doubling to 30 s), and the first message after is the value as it
  is; a peer that refuses it then, or is removed from peers.json, ends it.
* **Handles from a peer are never passed on raw.** Every `{"$stream"|"$watch"|"$promise": ID}` in a result (and that ID
  wherever else the result repeats it, like `stream.new`'s `id`) becomes a hub handle (`peercmds.Handles`, on
  `Peers.handles`: 32 hex digits, the same one for the same remote handle and principal) whose origin is the hub's
  (caller, command, resources) plus `remote: {machine, id}`. Using it (`stream.get {stream}`, `/api/watch?handle=`,
  `GET /api/stream/ID`) checks that origin on the hub, then goes to the peer with the remote id (the bytes are relayed
  from the peer's `/api/stream`, re-served with the hub's download headers). In memory only, `objects.TTL` after
  their last use, at most 10 000 per machine (its oldest go first: one machine's results never evict another's). A writer (`stream.new`'s `writer`) is a secret, not a handle: it is passed back as
  is, and `stream.send/finish` reach it with `machine`.
* **Registries are per machine**: `GET /api/cmd?machine=pc`, `/api/cmd/NAME?machine=pc` (the peer's own description),
  `command.list` with `machine`, `grovy help --machine pc`. Completion with `machine` (or a `pc:` prefix) asks the
  peer (3 s), prefixing what names a session or page: for you `/api/cmd-complete`; for anyone else, only when the
  hub's grants allow it the listing command on that machine, `/api/peer/complete` as the attested caller (the peer
  completes only what its grants let that caller list: never as the user). A forwarded caller gets none.

**Since 7c is merged:** the session and prompt commands that start or drive a Claude (`session.new/resume/restart/rename`, `prompt.send`, `prompt.side.send`) are in `grants.NOT_FORWARDED`, and refused on the hub already (before any ask: the peer would always refuse them); `project.*` and `issue.*` are `user_only`. Prompt ids (`grovy:prompt`) route by their `MACHINE:` prefix like sessions and pages.

**Limitations (7a).** Every forwarded call waits for the peer on the caller's thread, and one that isn't the user's
costs a second round trip (the resolve). A hub handle is lost when the hub restarts (the peer's handle isn't). Arguments are checked by the peer,
not the hub (version skew between the two can't refuse a call the peer accepts), so the hub's grants see only what
names a machine. A rule or derived watch over a remote watch holds a connection to the peer for as long as it runs.
The extensions (git, github, doc, overleaf, worktrees) still use their routes for another machine's sessions. A peer
can't call the hub (one-way link; later, with delegation).

### Machines (`machine.*`)

`grovylib/machinecmds.py` (commands, sampler) and `grovylib/hostinfo.py` (the only host-specific code). Both commands
are read-only, `caller_independent`, declare their `returns` schema, and are allowed by the default grants (deny them
in grants.json like any command: `machine.*`). Another machine's: `machine` beside the arguments (`--machine pc`),
forwarded like any command; neither takes a `machine` argument.

* **`machine.list`** → `[{name, here, state, last_seen, error, version}]`: this machine first (`here: true`, `state:
  "online"`, `last_seen: null`, `name` its short host name, as it names itself to peers), then each peer in
  peers.json with what the hub's link to it says (`Peer.status`): `connecting` (no fresh list yet), `online`, `stale`
  (its stream is up but its lists fail), `offline` (with `error`, why). `last_seen` (when it last answered, seconds,
  rounded down to the minute so a watch isn't told of every ping) is null for a peer never seen. `version` is
  Known&lt;string&gt;: this machine's (its newest git tag) or unknown; a peer's is always unknown here (the hub doesn't
  ask; `machine.get --machine pc` says it). A graft doesn't list its trunk: the link is one way, so a graft can't tell
  whether its trunk answers. Recomputed when a peer's state changes (that publishes "anything changed").
* **`machine.get`** → `{name, version, cores, cpu, load, memory: {total, available}, disks: [{mount, total, free}],
  uptime}`. Every measured field is **Known**: the value, or `{"$unknown": {"reason"}}` when this system can't tell
  (twig's `??`, `?.`, `match`, `is unknown` take it). Meaning, independent of the OS: `cpu` the whole percent of all
  cores' time spent busy (not idle, not waiting on I/O) since the previous measurement (at least ¼ s, at most 10 s
  back: a call with no recent measurement takes two, ¼ s apart); `load` the 1, 5 and 15 minute run-queue averages;
  `memory` bytes in all and bytes a new program could still get without swapping; `disks` one entry per local
  filesystem (on a block device or ZFS; once per device, at its shortest mount point; not tmpfs, proc, overlay,
  read-only images such as snaps, nor network filesystems, whose free space can hang): `total` bytes and `free` bytes
  an ordinary user can still write, each Known (a mount whose size can't be read; one that doesn't say it within
  `STATVFS_TIMEOUT`, 1 s, is `not answering`, and isn't asked again until that call returns, so a suspended pool or
  a dying USB disk never blocks a caller). A mount point is read as bytes and asked by its bytes; it is shown as
  UTF-8, with U+FFFD where it isn't. `uptime` whole seconds since the
  machine started. On Linux they come from `/proc` and `statvfs`; without `/proc` (macOS) `cpu`, `memory`, `disks`
  and `uptime` are unknown and `load` and `cores` still known (portable calls). A port adds a branch in
  `hostinfo.read()` only.
* **Steps, not every flicker.** Each value is given with a dead band: it moves only when the measurement is at least
  its step from the value last given, and is then rounded (bytes and cpu down, to whole MiB and a whole percent;
  load to the nearest 0.1): `STEP` cpu 5 points, load 0.1, memory 64 MiB, disks 256 MiB, or, when bigger, a `SHARE`
  of the whole: 1% of the memory (available), 0.5% of the disk (free), 1% of the cores (load). On a 256 GB, 64-core
  machine under load the fixed steps were noise (available memory moved by ~0.7 GB and the load by 0.2 between two
  2 s samples: a watch fired every sample); there the steps are 2.6 GB and 0.64. So two reads (and a watch) see the same
  value while nothing moved by a step; a value is never more than one step from the measurement. `uptime` is
  `volatile` (not a change for a watch or a rule's fingerprint). The dead band's centre is one per daemon, shared by
  every caller.
* **Sampler.** One `Machine` per Store (`machinecmds.machine_of`). A call reuses a measurement younger than `FRESH`
  (1 s) and starts the sampler thread, which measures every `SAMPLE_EVERY` (2 s) while a derived watch someone
  follows depends on the key `machine` (`Objects.watched`, a new accessor over `by_dep`), and exits `IDLE_STOP` (10 s)
  after the last such watch went and the last call (a watch being set up has called but isn't counted yet): with
  nothing watching, nothing is measured. **Whoever measures** (a call or the sampler) invalidates `machine` when the
  value moved (uptime aside), outside every lock, so a call between two rounds can't take a change from under a
  watch. Measurements are taken one at a time (`measuring`, each bounded) and the host is never read under the
  state lock. On a peer the same happens on the peer: a hub's watch there is a derived watch on the peer.
* **Across machines.** `machine.get --machine pc` is pc's numbers (forwarded, `peer:HUB/...` gets the peer's session
  defaults: allowed); a peer that doesn't answer is `unavailable` (nothing ran), which a watch or rule over it gets as
  an Err value (its map can `match … err(e) =>`, or `??` a default). A rule on the hub can follow
  `{"cmd": "machine.get", "machine": "pc", "map": …}` like any watch spec: see the guide's low-disk example and
  `tests/test_machine.py` (`TestMachinePeers`).
* **`notification.new {text, kind: done|error}`** (core, on the `notification` noun) is how a rule (or a script, or a
  session) tells you something: `Store._notify` like grovy's own (the phone, push, the notifier,
  `notification.list`). One line: control characters, new lines and invisible/bidirectional formatting characters
  become spaces (it can't fake a second line or reorder what's shown). Anyone's but yours says who sent it, always
  (`session a: …`, `a program on this computer: …`, `rule R (made by session a): …`), never passed off as grovy's;
  a session's (and its rules') is filed under that session, anyone else's under none (`""` to the notifier and push,
  whose title then says `grovy`); `input` ("needs you") is grovy's alone. A caller other than you is capped per principal
  (each session its own; every `local` program shares one, a new connection buys nothing), and a rule is charged both
  on its own bucket and on its creator's (a session's rules share the session's; your rules share one), so making or
  re-making rules buys no more (a chatty session can silence its own rules, never anyone else's): idle buckets (no
  send for an hour) are dropped. `NOTE_BURST` (3) at once, then one every `NOTE_EVERY` (60 s), at most `NOTE_HOUR` (30) an hour, then
  `unavailable` ("failed" buzzes the phone). The notifier's own per-session gap still applies. A peer's notification
  of no session reaches the hub's phone as `pc: …` (the hub relays session-less ones too).

**Limitations.** A disk stuck in statvfs keeps its thread until the call returns (one per such mount). A value that sits on a step's edge can still flip once per real move of a step. The CPU share's
window varies (¼ to 10 s for a call; 2 s under a watch). Disks are local only (no NFS/SMB/sshfs); a container's overlay
root isn't a disk here. A peer's version needs a call to it. No per-process numbers (that's `taskmgr`, later).

### Search (`search.find`, `grovylib/search.py`)

One query over everything grovy knows, answered as ranked, typed hits: `search.find {query, kinds?, limit, after?,
path?, machines?}` → `{query, hits, next, providers, kinds, here}`. A hit is `{kind, title, snippet, source (the
provider command), location (the machine), score (0..1), id, data (what it names: {session}, {path}, ...), actions:
[Callable {cmd, args, label, machine?}]}`; `actions[0]` opens it. The CLI is `grovy search WORDS [--kind K]` (the
words before the first option are the query: `cmdcli.search_words`), the REPL `search WORDS` or `? WORDS`
(`Repl.search_line`; an unpaired quote is part of the query, `? don't`; `search find` alone looks for "find";
`run $N.hits.0.actions.0` acts on a hit: `run` accepts a Callable's `label` and `machine`, shown through `tui.safe`),
the page `grovy.search` / ⋯ → Search everything (`extensions/search.js`, Ctrl+/), MCP and scripts the command. The
page runs one search at a time (typing while one runs searches once more, for the latest words, when it is done; 400 ms
debounce), and a hit's actions run through `grovy.runCallable` (`index.html`): the confirm a tap in the palette gets
(`mustConfirm`: destructive, with your full power, or only yours and not a read), and for **any command that isn't
a read** (its arguments are a hit's data, not what you typed: a tap must never run exec.new with a provider's argv)
or that grovy can't describe (its machine's list can't be had, or has no such command). The REPL's `run` asks before
a destructive or full-power one (`--yes` skips it). The confirm and each action's button name the real command
and machine, never only the provider's label. Another machine's session hit opens as `#/s/pc:a` (its `data.session`
already carries the machine).

**Providers come from the registry, not a list beside it.** A command becomes a provider by declaring `search=` when
it is defined (`registry.search_spec`; plugins pass it to `grovy.define`, `examples/plugin.py`). Native form,
`search=True` (or `{"kinds": [...]}`): it takes `{query, limit}` and answers `{hits, more}` (or a list of hits). Adapted
form: `{"kinds", "args": fn(q) -> its arguments (None: nothing to ask this time), "hits": fn(result, q) -> hits or
{hits, more}, "budget": seconds}` turns an existing list command into one (`session.list`, `page.list`,
`command.list`, `machine.list` in `search.py`; `files.find`, `files.line.find` (contents: only below the call's
`path` or the CLI's folder, never a guessed one), `taskmgr.process.list`, `transfer.list`, `http.server.list`,
`http.download.list`, `exec.list`, `archive.job.list` in their plugins). `q` gives `text`, `words`, `want` (how many to give), `path`, `cwd`, `is_user`,
`match(title, *more)` (every word must appear; the title counts more, its start most) and `snippet(text)`. Only a
command that looks can be one (not destructive, no handles). Unloading a plugin removes its commands, so its
providers. A file-content search (`grep`-like, path+line+text hits) joins with one keyword on its define:
`search={"kinds": ["text"], "args": lambda q: {"pattern": q.text, "path": q.path or q.cwd, "limit": q.want},
"hits": lambda r, q: [{"title": f"{m['path']}:{m['line']}", "snippet": m["text"], "data": {"path": m["path"],
"line": m["line"]}, "actions": [{"cmd": "files.get", "args": {"path": m["path"]}}]} for m in r["items"]]}` (adjust the
field names to its answer). Page extensions add page-side providers with `grovy.searcher(name, fn, {kinds})`; the
page's `grovy.search` merges them into the first page (`index.html`, `pageSearch`).

**Authority.** Every provider is called through the dispatcher **as the caller** (`registry.call`, `ask=False`): the
grants decide per provider exactly as for a direct call, and one they refuse (or would ask about) is `denied` in
`providers`. A hit's first action is checked too (`search.Checker`: `registry.decide` on its resolved arguments): a
hit whose open action the caller isn't *allowed* (deny or ask: the snippet would already show it) is left out; its
other actions the grants refuse are taken off. You pass (everything). An action with a `machine` (every action of
another machine's hits, and a local provider's that names one) is decided **here too**, as `peercmds.forward` would
decide that call before sending it (`peercmds.refusal`, shared with forward: a forwarded caller, user-only, `NEVER`,
`NOT_FORWARDED`, `full_power`, a `user_only_args` argument given; then `peercmds.route`'s resources, `pc:a` / `pc`,
and `registry.decide`): this machine's grants for the caller bind what search shows of other machines, besides
theirs. A local action giving a `user_only_args` argument is refused for anyone but you. A `machine` that isn't a
machine's name drops the action; this machine's own name is dropped from it (a call here). The call of another machine's
`search.find` is itself a forwarded call, decided here (`search.find(pc)`) before it is sent.
`session.history.find` (recent prompts and replies, the in-memory `HISTORY` events) shows only the sessions whose
conversation the caller may see (yours all; a session its own), like `session.history.get`.

**Isolation.** Providers run at once, each on its own thread with its budget (default 5 s; at most what is left of
the call's `DEADLINE`, 25 s, or of the caller's own wait). `Caller.deadline` carries the budget into a plugin's
`call.deadline`, so `files.find` ends its page in time instead of walking for 25 s. A provider that raises, is
refused, finds its plugin slots taken, or doesn't answer in time is a state in `providers` (`failed`, `denied`,
`unavailable`, `timeout`; `skipped`: it had nothing to ask, e.g. files with no folder for a caller without one;
`busy`: a plugin provider still running from an earlier search of the same caller, not started again), with its
error: never a guess, never silently dropped. Its thread is left to finish (its answer is ignored); its search slot
is given back when its budget ends (`Run.give_slot`), not when it returns (a plugin may ignore `call.deadline`: the
plugin host's own caps, `ROUTES_RUNNING` and `OTHER_PER_CALLER`, bound that thread), and until it returns the same
provider is `busy` for that caller (`search.RUNNING`), so a hung provider costs one thread, never every slot. Plugin
providers take `search.SLOTS`, per caller and across all of that caller's searches: `USER_AT_ONCE` (3) for you (of
`plugins.ROUTES_RUNNING`, 8: one search, or one per keystroke, never takes every slot from the phone and the
sessions), `OTHERS_AT_ONCE` (2) for anyone else (of `plugins.OTHER_PER_CALLER`, 3: one is left for whatever else it
does). A provider waits for a slot within its budget, and a free one goes to the waiter whose time ends first
(threads also start shortest budget first), so long walks (`files.find`, `files.line.find`) can't make quick
providers time out. When the plugin host is full anyway (`plugins.BUSY`), the call is tried again every 0.1 s until
its time is up. A hit that isn't one (no title, a bad kind) is counted (`bad_hits`), not shown. Limitation: the
slot key is `plugins._slot_key`, so every caller outside grovy with no session (your terminal's CLI and REPL, any
script: principal `local`) shares one key with the others of its kind: a runaway script's searches can make your
terminal's wait for slots (the phone's are yours, a separate key).

**Ranking and paging.** Scores are each provider's (clamped) or `q.match`; ties order by kind, title, machine,
source, id. A page is a merge of the providers' streams: a complete answer is sorted here, a partial one (`more`)
keeps the provider's order (its own ranking, so its prefix is stable as it is asked for more). A stream keeps the
order its first page gave it: `next` records which streams were sorted here (`s`), so one partial on page one and
complete on page two isn't re-sorted (that showed some hits twice and skipped others). `next` (opaque) records
how many of each provider's hits the pages so far used, plus a fingerprint of query/kinds/path/machines and the
caller's folder (files are found below it; another search's `next` is `invalid`); the next page asks each provider for that many plus a page and goes on from there, so
with the same data no hit repeats or is skipped. A provider that can't go deeper (gave nothing new) ends the paging.
Hits that are the same thing (machine, kind, id) are shown once per page.

**Other machines.** Each peer that is `online` is one more provider: its own `search.find`, forwarded as usual
(`peercmds`, the caller's principal, the peer's grants, this machine's grants), with its own budget, `PEER_BUDGET`
(8 s: a slow machine can't hold up every search), as the forwarded call's wait. Deeper than one of its pages
(`LIMIT_MAX`, 200) it is asked page after page with its own `next`, up to what this search needs (`WANT_MAX`). Its
hits keep their provider's name as `source`, get `location` = the peer, and their actions `machine` = the peer. A
forwarded search isn't forwarded on (one hop). `machines` limits where it looks (this machine by its `here` name); a
name that is no machine (or one a forwarded call can't reach) is an `unavailable` entry in `providers`, never just an
empty answer.

**Watchable.** `search.find` is a read command whose `depends` is the union of its providers' own keys (formatted
with the arguments each would get) plus `command` (providers come and go) and `peers`; `every=2`. A watch over it
therefore changes when a session, page, transfer, process, server or a plugin's own key changes. A provider without
depends (`files.find`, a peer's) can't make it change: its status says `live: false`. The keys are computed again
at every recompute (`Objects._redepend`, for any command whose `depends` is a function): a provider loaded later
makes the watch recompute (`command`), and from then on its own keys are followed too. search.find is
`cwd_dependent`: its watch key includes the caller's folder (files are found below it), and its `depends` gets the
caller (the files providers' keys are formatted with that folder).

**Images and other non-text things.** What is feasible with the standard library is searching their *names and
metadata*: files by name already cover images; a plugin could add width/height/format from the header bytes (PNG,
GIF, JPEG SOF; no EXIF parsing needed for that), and attachments (`uploads.py`) by name and size. grovy doesn't look
at what an image shows (no OCR, no captioning): a hit never claims to.

**Limitations.** Messages are the recent in-memory history only (`HISTORY` events a session); older ones:
`session.history.get --q`. Files by name walk at most `SEARCH_DEPTH` (5) levels below the folder, depth first in name
order, within the budget (a huge tree gives a partial, `more` page). Page searchers answer on the first page only.
Docs, git branches/commits and other machines' files need providers of their own (not wired yet). A page that ran
past a provider's `WANT_MAX` (500) hits stops there.

### Objects: watches, streams, promises (phase 3)

**Objects and grants together.** A watch never asks: a grant saying `ask` for its read command refuses the watch at
once (it would be recomputed again and again with nobody to wait on the phone), and recomputes run with `ask=False`.
A command that makes a handle (`handles=True`: `stream.new`) needs a grant that *allows* it, never one that asks,
since the handle's origin is checked again on every use and an OK covers one call only. A caller-independent watch is
recomputed as the internal principal `grovy`, which grants don't restrict; every watcher is still authorized on its
own before each message. An edit of `grants.json` is noticed on the next quiet tick of any watch
(`grants.on_change` → `Objects.grants_changed`), so watches no longer allowed end without waiting for a change.
Of a socket's connection slots, long-lived ones (a watch, a `stream.get` that waits) may hold at most
`LONG_SESSION` (8) on a session's own socket and `LONG_SHARED` (32) on the shared one; more are refused
`unavailable`, so hooks, status lines and commands always find room.


`grovylib/objects.py`, owned by Store as `store.objects`. State is watched, history is streamed, actions are called.

* **Handles.** A stream, promise or cell is named by an unguessable id (32 hex digits), written in JSON as
  `{"$stream": id}`, `{"$promise": id}`, `{"$watch": id}` (`objects.handle_id` reads either form). Each records its
  **origin** (the caller, the command, the resources that made it): every access (a read, a watch message, a write)
  asks `registry.authorize` again whether that origin is still allowed; if not, `denied`, for every holder. Its write
  side (a stream's **writer**, a promise's **resolver**, a cell's id) goes only to the creator and is stored only
  as a SHA-256. A handle lives until its TTL (default 24 h after its last change, at most 30 days, at most 7 for a stream
  not made by you; a persistent cell has none), or until it is removed (`stream.remove` with the writer, or, yours
  alone, `stream.remove --stream ID` for any stream `stream.list` shows; `objects.revoke`); the daemon's loop sweeps.
* **Versions** are `EPOCH:N`: the epoch is new at every daemon start, so a version from before a restart never
  matches; N is one counter for everything in the daemon. `objects.touch(key)` bumps a key's version and is called
  **under `Store.lock`, in the critical section that makes the change** (today: `page:ID`, by `publish_page`,
  `share_page`, `_drop_page`). `check_version(v, key)` is then checked in the critical section of the next change,
  so `if_version` is atomic with respect to grovy's state. **`page.new` takes `if_version`** (the `at` that
  `page.get`/`page.list`/`page.new` return, or a watch's version): a conflict when the page changed since, or doesn't
  exist. Keys only invalidated (below) are bumped outside the lock: they are not usable for `if_version`.
* **Derived watches** over read commands. A command declares `depends` (invalidation keys formatted with its
  resolved arguments: `session.get` → `session:{session}`, `session.list` → `session`, `page.*` → `page`,
  `stream.get` → `stream:{stream}`, `ask.list` → `ask`, `command.*` → `command`, `plugin.list` → `plugin`,
  `theme.get`/`extension.list` → `appearance`, `model.get` → `model`, `widget.*` → `widget`, `stream.list` →
  `streams`), `caller_independent` and `volatile` (result fields that aren't state, like
  `session.get`'s `now`, left out of the change hash). `Store.publish(name)` invalidates `session`, `session:NAME`
  and `page` (`publish(None)`: everything). A watcher subscribes by calling the command once (so arguments, existence
  and authorization are checked then; a failure refuses the watch); watchers with the same command, resolved
  arguments and **principal** (caller principal and session; not cwd, the caller's own claim) share one computation,
  across principals only for a `caller_independent` command, which is then recomputed as `grovy` itself (so one
  watcher's denied grant can't poison the others; each is authorized on its own). A worker hands dirty watches to at
  most 4 recomputation threads at once, each watch at most every 0.1 s, outside every lock (a slow read command
  delays only its own watchers; of the watches ready, the one computed longest ago goes first, so watches slower than
  their interval can't take every slot for good); a version never goes back. An invalidation that lands while a watch's first value is
  being computed marks it dirty (a global invalidation counter), so a quiet session's watch can't stay stale. A watch
  may not pass `wait` (`stream.get`'s long poll): the watch itself waits. Limits: 512 distinct derived watches, 32
  live watches per caller other than the user (a session's per session; a session-less socket caller, all "local",
  per connection, with 128 for all of them together; the phone's are capped per client address); past them,
  `unavailable`. A result whose keys can't be sorted together (`1` and `"a"`) is refused by the registry as not JSON
  (`failed`); the change hash never raises, and a recomputation that fails in any way still gives back its slot. A recompute resolves the arguments again; if they now name other resources than when the watch was made (a folder of a canonical path swapped for a symlink), the value is `conflict` instead of the result, since every watcher was authorized on the first resources only (a caller-independent recompute runs as `grovy`, whom grants don't restrict); it reads normally again once they name the same. A watcher hears only when the value's hash changed, the first message at once, changes it didn't read
  coalesced into one, at most one per its chosen `min` interval. Every message re-checks the watcher's authorization;
  `objects.grants_changed()` (for phase 2) wakes every watcher to do so: one no longer allowed gets a last message
  whose reading is `denied`, then the end. A read command without `depends` only recomputes on `invalidate("*")`
  (`publish(None)`, which only peers' changes call) or a grants change: whatever its answer reads must have a key,
  invalidated where it changes (`ask_open`/`_ask_end`/`ask_answer`/`refuse_asks` → `ask`; the registry's
  `on_change` → `command`; plugin load/unload/warn → `plugin`; the theme/extension/model setters, HTTP and command
  alike, → `appearance`/`model`; edited theme, extension or widget files, noticed by `refresh_index` on a page load
  or the daemon's 10 s loop → `appearance`, `widget`).
  The version of a derived value is the counter taken when its computation began, so a change racing the
  computation gives a spurious conflict, never a lost one.
* **Cells and promises** (Python API for now: `cell_new/cell_set`, `promise_new/promise_settle`; plugins get them in
  phase 5). A promise settles once (a second time: `conflict`); its watch value is `{state, value|error}`.
* **Streams.** Offset-addressed bytes, `open` → `closed` | `failed(error)`. From bytes (`stream.new` with
  `data` base64 or `text`, then closed unless `open: true`), appended with `stream.send {writer, data|text, at?}`
  (`at`: the size the writer believes, a mismatch is `conflict` with the real size: how a writer resumes), ended
  with `stream.finish {writer, error?}`. On disk under `$STATE/objects/streams/` as `ID.json` (meta, rewritten
  atomically) and 1 MB segments `ID.NNNNNN`; the size is what the segments hold, so a torn append is kept, never
  lost track of. An open stream keeps at least its last 16 MB, dropping whole segments; reading before what is kept is
  **`gone`** (a new error code: HTTP 410, exit 7) with `data.earliest`. 100 MB per stream, 1 GB for all, 10 000
  streams; and per caller other than you (a session; a rule counts as its creator) 500 streams and 256 MB: past
  those, `invalid` / `unavailable`, never silent loss. `stream.list` (yours) shows every stream, who made it and what
  it keeps on disk. **From a path** (`stream.new {path}`,
  `grovy:path`: made absolute against the caller's cwd and canonical before any grant sees it): served from disk,
  not copied; device, inode, size and mtime are recorded and checked before and during every read, so it is the
  original bytes or a `conflict` (a download that changes midway is cut short of its Content-Length); with
  `identity` ({dev, ino, size, mtime_ns, ctime_ns}, the stat the caller computed a range from) a different file
  there already, or this one changed, is `conflict` at creation. Recorded:
  device, inode, size, mtime **and ctime** (mtime can be set back with `utime`, ctime can't); on creation and on
  every open, the path the system gives for the fd (Linux `/proc/self/fd/N`, macOS `F_GETPATH`) must be the resolved
  path itself, so a symlink swapped in after the grant saw the realpath is refused. Where the system can't name an
  fd, a weaker check: the path is still canonical and names the fd's device and inode (a swap between the two
  checks isn't caught there). A read's file is held by a `Chunks` object whose `close()` releases it even unread. Watching a
  stream gives `{state, size, earliest, name, type, error?}`: follow it by watching, then reading from your offset.
* **Locks.** `objects.cond` guards only in-memory bookkeeping, because `touch` takes it under `Store.lock` (every
  page change, and `publish` on every hook event): no file I/O ever happens under it. Decisions are made under it,
  then appends, meta writes, fsyncs and unlinks happen after, ordered by each stream's own `io` lock (removal waits
  for an append in flight, and unlinks the known segment range, never by listing the folder) or by `save_lock` for
  `promises.json`/`cells.json`. Disk bytes are reserved under cond before writing and given back for what wasn't
  written; a failed `stream.new` leaves no file. A stream's state is set before its first byte, so a closed one
  never drops the start of what it was given. Cells' and promises' values: 32 MB in all.
* **Persistence** (`$STATE/objects/`): closed streams survive until their TTL (an open stream's appends refresh it
  without rewriting its meta; at start it is taken from its last segment's mtime; the window unlinks segments before
  rewriting the meta, so at start `earliest` is at least the first segment still there, and the bytes counted are
  the segments' own); an open stream whose writer is
  outside (a CLI pipe, a script) stays open and its writer continues; one whose writer was the daemon's own
  (`inside`, a plugin's) is marked failed `interrupted`, its bytes kept. Promises are kept in `promises.json`:
  pending ones are rejected `interrupted` at start (never resurrected); persistent cells in `cells.json`; other
  cells and all derived watches are memory only (watchers reconnect and get "changed" first).
* **Transports.** `stream.new/get/send/finish/remove` are commands (HTTP, socket, `grovy call`). HTTP:
  `GET /api/stream/ID?from=N` sends the bytes from N to what the stream holds now as a download, with
  `_send_file`'s headers (attachment, octet-stream whatever its type, nosniff, CSP none) and `X-Grovy-Stream-State`
  / `-Size` / `-Next`; `GET /api/watch?cmd=NAME&args=JSON&min=S` or `?handle=ID` is server-sent events, one `data:`
  per change (`{version, result|error}` for a command, `{version, value|error}` for a handle), `{"end": true}` last;
  16 per client address (older ones ended). Socket: `{"type": "watch", "cmd", "args" | "handle", "min"}` streams
  JSON lines, `{"ping": 1}` every 15 s. Watching is a transport, not a command (there is no `watch` noun). Python:
  `grovy.watch(name, **args)` / `grovy.watch(handle=h)`, `grovy.read(h, follow=)`, `grovy.stream_new(data | path=)`,
  `grovy.stream_open(name)` → `Writer` (`write`, `close`, `fail`, a context manager). CLI: `grovy watch NOUN VERB
  [args] [--min S] [--count N]` / `grovy watch --handle ID` (JSON lines), `grovy stream new [FILE | --path FILE]`
  (from stdin: `make | grovy stream new --name build.log`, the id printed at once, open until the pipe ends),
  `grovy stream get ID [--from N] [--max BYTES] [--follow] > out` (the bytes; `--stream ID` too; with `--json` or
  `--wait` it is the `stream.get` command itself, its result as JSON).

**Limitations (phase 3).** Not yet on these objects (kept working on their older paths, for phases 4–5): live cards
(`grovy.show`/`Live`/`liveNode`; a widget whose data is a watch), `grovy.download`'s `/xfile/` offers, uploads,
`grovy tail`, jobs (`--detach`), and the read-only watch for sandboxed pages (needs the user's agreement). (Watch
combinators and notifications as records came with phase 6b: "twig in grovy".) Cells have no commands yet (no core
noun for them), only the Python API; promises have `promise.get` (shell phase 4). `page.new` and `page.remove` take `if_version`; a session's
version (`session:NAME`, the `at` of `session.get`/`session.list`) moves under `Store.lock` when it stops or starts
(`_set`, into or out of `exited`), is renamed or forgotten (by `Store.forget`, or by reconcile seeing it gone from
sessions.json or its `created` changed), or appears anew (`_session`): not with every working/idle flip (an ask about a busy
session would never hold). No session command takes `if_version` from callers yet. A watch on another machine is
followed there (see "Commands on other machines"). A recomputation can't be interrupted: a read command that hangs holds one of the 4 threads.
Outside Linux and macOS a file stream's symlink check is the weaker one above.

## twig

The pure expression language of [`commands.md`](commands.md) §5, phase 6a: the language only. One parser (Python,
`grovylib/twig.py`) desugars text to a versioned JSON **core**; two evaluators run the core, `grovylib/twig.py` and
`extensions/twig.js` (a plain library setting `window.grovyTwig`, not a `grovy.extension`; it evaluates core only),
and must agree exactly: `tests/twig_conformance.json` (~510 cases: `src`/`core`, `input`, `env`, `fuel` → `expect`,
a parse `error`, or `check` errors) runs through both (`tests/test_twig.py`, the JS side via `node
tests/twig_check.js`), plus a seeded differential test of 4000 random cores with tight fuel (results and their `dumps()` text must match). The two evaluators are
written line for line alike, fuel charged at the same places: change both, and add a case. `grovy twig EXPR [--input
JSON] [--env JSON] [--schema JSON] [--fuel N] [--core | --print]` tries one locally (no daemon; exit 1 on an Err).
How grovy uses it (function arguments, watches, grant conditions, rules): "twig in grovy" below.

**Syntax.** Literals (`1`, `2.5e3`, `"s"`/`'s'` with JSON escapes and `\u{1F600}`, `true false null`), lists, records
(`{a: 1, "b c": 2, name}`), `.field`, `.0` (after a member `.` only an integer: `t.0.1` is two fields), `[i]`, `?.`,
calls, `name(args)` and method sugar `x.name(args)` = `name(x, args)` for built-ins only (to call a function in a
field: `(r.f)(x)`; a built-in can't be a value: `len(_)`), lambdas `x => e`, `(a, b) => e`, `() => e` with
destructuring `([a, b]) =>`, `({name, age: a}) =>`, `let p = e; body`, `match e { ok(p) => …, err(e) => …,
unknown(u) => …, none => …, _ => … }`, `e is err|unknown|none|ok`, `c ? a : b`, `x |> f` (a built-in name on the
right gets x as its first argument: `xs |> take(5)`, `xs |> len`; anything else is applied: `x |> (y => …)`,
`x |> (_.a)`; the right side is a postfix expression or a lambda), `//` comments. Precedence, loosest first: `let`
and lambdas, `|>`, `?:`, `||`, `&&`, `== != is`, `< <= > >=`, `??` (right-assoc; tighter than comparisons, as in
Swift/Kotlin, so `s.used ?? 0 > 90` is `(s.used ?? 0) > 90`), `+ -`, `* / %`, unary `! -`, postfix. Locals may
shadow built-ins; a free variable comes from the `env` record (unbound → `Err unbound`).

**The `_` rule** (syntactic: callee names are known when parsing): `_` turns the innermost enclosing **boundary** into
`_ => …`. Boundaries are the places that take a function: the function parameter of a built-in that takes one
(`twig.FN_PARAMS`: `map filter sort_by flat_map any all count group_by` their 2nd argument, `reduce` its 3rd,
`bind` its 1st; the receiver or piped value counts as the 1st), every argument of an applied function (`f(…)`,
`(x => …)(…)`), and the right side of `|>` when it is applied (`x |> (_.a)`); else the whole expression. A built-in's
**value arguments are transparent**, as is a method's receiver: `xs.filter(len(_.name) > 3)`, `xs.map(round(_.cpu))`,
`_.path.starts_with(_.root)`, `zip(_.a, _.b)`, `str(_.x)`, `x |> take(_.n)` all mean what they read
(`_.tasks.filter(_.cpu > 50)` = `s => s.tasks.filter(t => t.cpu > 50)`). Parse errors, because they would silently
mean something else: a `_` inside an explicit lambda's body (`_.o.keys().map(k => _.o[k])`: "inside `x => …`, name
the outer value instead of `_`"; a boundary inside the body may use its own `_`: `x => x.items.map(_.a)`), a `_` in a
`let`'s value (`let f = _ + 1; …`), and a bare `_` where a function is expected (`xs.sort_by(_)`, `xs.all(_)`,
`xs |> _`). A bare `_` as an applied function's argument belongs to the boundary outside (`f(_)` = `x => f(x)`).
Every `_` in one boundary is the same argument (`_ * _` squares). `_ => e` writes that function out: its
body is a boundary of its own, so `_ => _` is the identity (where a bare `_` is refused) and `_ => _.a` is `_.a`;
the core is the same `["fn", ["_"], e]`, which `to_text` prints back as `_ => …` wherever the placeholder form
wouldn't read the same. `_` is no other parameter (`(_, x) =>`, `(_) =>`, inside a pattern: name it).

**Core** (`["twig", 1, expr]`; the semantics are defined here). A JSON string is a **variable**; a number, bool or
null is itself; everything else is `[head, ...]`: `["lit", json]` (string literals and constant data), `["list",
e...]`, `["record", [k, e]...]`, `["fn", [pattern...], body]` (pattern: a name, `["tuple", p...]`, `["fields", [k,
p]...]`), `["call", builtin, e...]`, `["apply", f, e...]`, `[".", e, name | index]`, `["?.", e, tmp, chain]` (tmp is
bound to e's value in chain, the rest of the postfix chain: `a?.b.c` short-circuits whole), `["index", e, i]`, `["??",
a, b]`, `["and"|"or", a, b]`, `["not", e]`, `["neg", e]`, `[op, a, b]` for `+ - * / % == != < <= > >=`, `["if", c, a,
b]`, `["let", pattern, value, body]`, `["match", e, [kind, pattern|null, body]...]` (kind `ok err unknown none _`),
`["is", e, [kind...]]`. The parser's temporaries are `$1`, `$2`…, the placeholder parameter is `_`: neither can
clash with a name written in source. `validate()` checks a core's shape (forms, built-in names and arities, depth,
numbers that fit a double, no name bound twice by one function, `let` or arm, as the parser refuses, and no lone
surrogate in a name: variable, field, record key or pattern key; values get U+FFFD instead) in both evaluators; a bad
one runs to `Err bad_core`. A field index may be written `1.0` (JS can't tell it from `1`); it is `1`. `to_text(core)` prints source that
compiles back to the same core for everything the parser produces (a test round-trips every conformance case). A
hand-written core may not have a text form that parses back identically (a `_` parameter that isn't used as the
placeholder in a way `_ => …` can't say either, e.g. one of several parameters): it prints with a named parameter (`it`) instead, equivalent but
not identical; `round_trips(core)` tells, and `to_text(core, exact=True)` raises then. A field that is a string but
not a name (`[".", e, "0"]`, `[".", e, "a b"]`) has no text form at all: it prints as `e["0"]` (an `index`, the
same value, a different error message on a list), which `round_trips` reports. A piped `-_ |> f` prints back as a
pipe, so that `_` stays where it was read. Use the exact form before
showing a core to a person as what will run.

**Values and their JSON.** JSON values, plus three that JSON lacks: `null` is **None** (absent, and we know it);
`{"$unknown": {"reason", "since"?}}` is **Unknown**; `{"$err": {"code", "message"}}` is **Err**; a function is
returned as `{"$fn": arguments-it-still-takes}` and can't be passed in. A record whose only key is `$err`, `$unknown`
or `$fn` would read back as one of these, so building one (literal, `group_by`, `pick`, `omit`, `merge`) is `Err arg`.
Unknown and Err pass through every operation and built-in (the first, left to right, wins) except `??`, `?.`,
`match`, `is`, `&&`/`||` (CEL's rule: a deciding `false`/`true` on either side wins over an Err or Unknown on the
other), `any`/`all` (likewise, as CEL's `exists`/`all`: a `true` for `any`, a `false` for `all` wins wherever it is;
otherwise the first Err or Unknown; a non-bool result counts as an Err) and a lambda's arguments (a function gets them as values; an Err inside a list stays there: `[1, 0].map(1 /
_)` is `[1, Err]`). `.x` on None is `Err type`; `?.` returns None, Unknown or Err as they are. A missing field is
`Err no_field` (CEL), which `??` collapses. `match` with no arm for None/Unknown/Err returns the value; for anything
else `Err no_match`. Records are compared and iterated in code-point key order (`keys`, `values`, `entries` too),
never in insertion order (JS reorders integer-like keys).

**Numbers** are what JSON and JS have: IEEE doubles. An integer is a number that is integral and within ±(2⁵³−1);
the Python side normalises (integral floats to int, larger ints to float, no -0) so both see one representation.
Every result of `+ - * / %` (and `sum`) must lie within ±(2⁵³−1), else `Err overflow`: no silent rounding, no
Infinity. Literals and input may be larger (`1e300` is a value; `1e300 + 1` is an overflow), and `neg`, `abs`,
`round`/`floor`/`ceil` keep them. A number with no double at all (an integer of 2¹⁰²⁴ − 2⁹⁷⁰ or more, which rounds to 2¹⁰²⁴, a literal of
over 400 digits) is "number too large": a parse error, `bad_core`, or `bad_input`; `/` and `%` by zero are `Err div_zero` (no Infinity or NaN ever). `/` is real division
(`7 / 2` = 3.5); `%` truncates toward zero (JS, CEL); `round` is half away from zero. `1 == 1.0`; cross-type `==` is
`false` (CEL), and an Err or Unknown anywhere *inside* either side of `==`/`!=` (or in `contains`/`unique`) is the
result, the first found (lists in order, records by key): errors are never compared as data; `<` etc. only between
two numbers or two strings (code-point order). `str(x)` formats as JS's
`String(x)` (`1e+21`, `1e-7`). Strings count code points; lone surrogates become U+FFFD on the way in.
`encode` writes record keys sorted and integral floats below 10²¹ as integers; `dumps(json)` (both evaluators) is the
canonical text, byte for byte the same on both sides (keys in code-point order, no spaces, numbers as JS writes
them), for hashing or comparing results.

**Built-ins** (`twig.ARITY`, only ever added to): lists `map filter reduce(xs, init, (acc, x) => …) sort_by sort
reverse take drop zip flat_map any all count(xs, f?) sum min max group_by unique range(n | a, b) len`; records
`keys values entries merge pick omit has`, field access and `[k]`; strings `+ len lower upper trim split join
contains starts_with ends_with replace matches glob str`; numbers `round floor ceil abs clamp`, sizes
`bytes("1.5M")`; time `duration("1h30m")` (seconds; `now` is passed in as data: the REPL and `grovy twig` give it,
below); functions `bind(f, args…)` (`f.bind(a)`: explicit partial application, never
automatic currying) and `|>`. `sort_by`/`sort`/`min`/`max` take all numbers or all strings; `group_by` keys are
strings; `min`/`max` of `[]` is None; `contains` works on strings and (deep equality) lists; `trim` strips ASCII
whitespace only. `matches` is a linear-time regex subset (literals, `.`, classes `[a-z]`/`[^…]`, `\d \w \s` and
`\D \W \S`, `\n \t \r`, escaped punctuation, groups, `|`, `* + ?`, `^ $`; no `{n,m}`, backreferences or lookaround),
compiled to a Thompson NFA and simulated without backtracking (`^(a+)+$` is fast), search semantics; the same code
in both evaluators. `glob(s, pattern)` matches the whole of `s` against a shell glob: `*` any run, `?` one character,
`[abc]` `[a-z]` `[!a]`/`[^a]` one of a set (`]` first is in it, `-` first or last is itself, an unclosed `[` is
itself), `\x` x itself; none of them matches `/` (so `glob(_.path, "/home/*/x")` stays in one folder); code points,
case-sensitive, a leading dot matched like any character. It is the classic star-backtracking matcher (O(n·m) at
worst): one fuel per step and per range of a set tried, charged every 64 steps as it goes, so `*a*a*a*b` on a long
text stops at the budget; a pattern over 1000 characters is `Err arg`. `bytes(s)`: digits with an optional
fraction, then nothing, `B`, or K M G T P (either case: powers of 1024, as grovy shows sizes) optionally followed by
`B` or `iB` (`"1KB"` = `"1KiB"` = `"1K"` = 1024: no SI units, write `1000000`); rounded half up to an integer;
no sign, exponent or space (`Err arg`); over 2⁵³−1 `Err overflow`. A size literal (`10M`) was not added: it would be
new syntax in both parsers' consumers for what a call says as plainly. Watches are composed outside the language, by a watch spec (`map`/`filter`/`zip`/`every`: "twig in
grovy"), not by built-ins. `lower`/`upper` use each runtime's Unicode tables: a character newer than one side's tables could case
differently.

**Fuel and limits.** Fuel (default 1,000,000) is charged one per node evaluated, plus what is produced: one per
element, field or character of every list, record or string built (literals, `+`, `map`, `range`, `join`, …), `zip`
and `entries` 3 per pair, `sort`/`sort_by` n + n·⌈log₂ n⌉, `matches` (len(text)+1)·(len(pattern)+1), one per node
scanned or compared by `==`/`contains`/`unique`, and string work at one per 64 characters (`==` and `<` on strings,
record keys matched by `==` and `unique`, `contains`, `starts_with`, `ends_with`, `split`, `replace`, `trim`,
`lower`, `upper`, `duration`, `has`, `pick`/`omit` keys, `[key]`, `group_by` keys, string sort keys per comparison
round). A literal is decoded once per run and costs its size / 64 each time it's evaluated. Environments are
linked lists: binding costs one per 4 pattern nodes bound at once (a function's parameters together, a `let`, an arm;
`bind` one per 4 arguments it holds), and looking a name up one per 16 names passed over on the way, so a function of
thousands of parameters can't make each lookup or call walk them for one fuel. A `match` and an `is` are charged
as one node, so neither may repeat a kind (`a second err arm can never match`, `none is listed twice`) nor have an
arm after `_` (parser and `bad core` alike): at most five arms, four kinds. Running out is fatal: the whole result is `Err fuel`; `??` can't catch it (nor `limit`).
**Size**: every list or record built is measured, its total size (1 per value, plus the characters of strings and
keys, and the code, message and reason of an Err or Unknown inside, nested, a part shared n times counted n
times: what encoding it would write) memoised per object so a shared
part costs once; over 1,000,000 is `Err limit` ("value too large"). So `let a1 = [a0, a0]; …` doubling and
`range(2000).map(i => big)` stop early, and the encoded result is bounded. `join` and `replace` compute their
result's length first and refuse before building. Input itself isn't capped, but wrapping or returning one over the
limit is. User text quoted in an error message (a missing field's name, an unreadable duration, an unbound name) is
cut to 200 characters plus "…", so an error never carries a copy of a huge string. A core is at most 1,000,000 in
size (nodes plus characters, literals included: `bad core: too large`). Other limits:
evaluation nested deeper than 200 (function calls included: there is no recursion, but `(x => x(x))(x => x(x))` is
expressible and stops here), core deeper than 100 (also the parser's limit, so a 120-term `a + b + …` is refused),
values deeper than 64 to compare, pass in or return, patterns over 1000 characters or 50 nested groups, source over
64 KB. The parser counts nesting in patterns and `?.` chains too: too deep is a parse error, never a crash. `range(10000) |> xs => xs.flat_map(x => xs.map(y => [x, y]))` runs out of fuel in ~1.5 s in Python, a few ms
in node. Python's own recursion stays under ~5 frames per level, inside the default limit. `run` never raises: an
unexpected exception in either evaluator is `Err internal`, JS's RangeError and Python's RecursionError/MemoryError
are `Err limit`.

**Type checking** (`twig.check(core, input=schema, env=schema, positions=)`, positions from `twig.parse`): types are
grovy schemas (`schema.py`'s subset, checked with `check_schema` first: a bad schema or core is one error, never an
exception; `$ref` domain types are "anything"). It never rejects valid code on a guess: record literals are open
types (one function may be given differently shaped records), and a missing field under `??`, `?.` or a
`has(x, "f") && …` guard is only a **warning** (`"severity": "warning"`; errors have no severity). It reports, with
line/col: unknown fields on records with known properties (`additionalProperties` false, or absent with properties
given: `schema.validate`'s rule) with the nearest name (transpositions first: `mpa` → `map`), tagged unions (a field in no branch), tuples
(`.2` of a pair), fields of scalars and lists, unknown free variables against an env schema, what built-ins and
operators expect against what they get when both sides are known single kinds, lambda arity (applied, or given to a
built-in), a non-function applied to the input, a string literal compared (`==`/`!=`) with an enum- or const-typed value it
can never equal (a typo in a deny rule would fail open), and, as a warning, `x.f is none` on a property that isn't
required (a missing field is an Err, not none: use `has` or `??`). Functions are checked where applied, with that place's argument
types (no recursion, so it terminates; capped at 50,000 steps, types compared and scopes copied counting by their
size). A type the checker builds (`[x, x]`, `{a: x}`, `map`, `zip`, `group_by`) over 200 nodes becomes just its kind
(`list`, `record`): applications grow types exponentially (`f(x) = {a: x, b: x}` applied 2¹² times), and checking stays
fast; a schema given counts as one node. It doesn't check: anything typed "any", nullability
(`.x` on a value that may be null), bodies of functions never applied (e.g. the result, unless an `input` schema is
given), `match` exhaustiveness, `??` making sense. Optional fields: test with `has(r, "f")` or default with `r.f ?? d` (a
missing field is `Err no_field`, never None). A variable's error points at the node around it (variables carry
no position of their own).

## twig in grovy

Phase 6b of [`commands.md`](commands.md) §5–6: twig at the boundary of commands, in watches, in grant conditions,
and rules. One rule throughout: **grovy never evaluates code a principal sends, only twig, in the daemon, with a fuel
budget, never under `Store.lock`** (the hook path never runs twig).

**Functions as arguments** (`grovylib/fns.py`). A schema says an argument is a function with the keyword
`{"fn": {"input": SCHEMA, "env": SCHEMA}}` (both optional; it stands alone, like `$ref`, but for a `type` of
`string`/`array`, which `fns.fn_schema` adds so a form or the CLI offers text; `type_label` says "twig (text)"). The value
is twig **source** (a string: parsed, then `twig.check`ed against `input`) or its **core** (an array: at most
`fns.CORE_MAX` (256 KB) of JSON, `validate`d, then checked the same way); either way the command gets the core. A
parse or type error is `invalid`, its message with `line:col`, and `data.errors` = `[{message, line, col}]`
(warnings don't refuse). The CLI and `?map=`/`?filter=` read such text as source, or as core only when it is a JSON
array starting `["twig", …` (`fns.as_core`: `["a"]` and `[_.a, _.b]` are source; `@FILE` reads either).
**Budgets.** Every principal but you (a session; `local` programs together; a rule counts as its creator) has one
fuel budget for all the twig it makes grovy run, where/sort_by, watch map/filter and rule functions alike
(`fns.budget_key`, `BUDGET_RATE` 500,000 a second, `BUDGET_BURST` 1,000,000; `twig.run(stats=)` reports what a run
used). A session's budget is keyed by its stable id (a rename keeps it); each `local` connection has its own, under
a ceiling of 4 budgets for all of them: each run gets at most what is left; spent, a where call is `unavailable` and a function gives Err `budget`.
A read command called with a function argument is never computed as `grovy` for everyone (not
`caller_independent` then): each caller's own, charged to it. **`where` and `sort_by`** on `session.list` and `page.list` are the first: one `twig.run` over the whole list
(`map` of the function, so one budget, `fns.FUEL_WHERE` = 200,000, for every item), evaluated by the command outside
the lock. A condition that gives anything but true or false for some item (an Err such as a missing field, an
Unknown, null) makes the call `invalid`, naming the item: never a guess (default with `??`). `sort_by` keys must be
all numbers or all strings. A page's item schema is exact (a misspelt field is `invalid` before running); a session
summary's lists its usual fields with their types (the state is an enum, so `== "idel"` is caught) but stays open, since
sessions carry more fields than it lists: a field no session has is the runtime "no field" error instead.
`session.list` and `session.get` now also give each session's `at` (its version), read in the same critical section.

**Derived watches** (`grovylib/watches.py`). A **watch spec** says what to follow: `{"cmd", "args"}` (a read
command, the derived watch of "Objects"), `{"handle": ID}`, `{"every": "5m" | seconds}` (Watch&lt;Time&gt;: the time
now, at once and then every interval, 1 s to a week), `{"zip": [SPEC, …]}` (2–8 parts, nested at most 4 deep, at most `PARTS_MAX` (16) commands, handles and times in
one spec: the
list of their values, first once each has one, then at any part's change), each with optional `"filter"` (Fn&lt;T,
Bool&gt;) and `"map"` (Fn&lt;T, U&gt;), applied in that order, checked against the command's `returns` schema when it
declares one. A mapped watch says "changed" **only when the function's output changes** (canonical `dumps` hash),
which is what gives rules their edges. A part's error reaches its function as an Err value (`{"$err"}`), so `??`
works; a part no longer allowed, or removed, ends the whole watch with that error. A filter that gives anything but a
bool is said as the watch's value (an Err), never treated as false. Each watcher runs its own functions, on its own
transport thread (`fns.FUEL_WATCH` = 100,000 per change), outside every lock; each command or handle part is an
ordinary subscription, authorized and counted (`SUBS_PER_CALLER`…) as one, an `every` part too. Transports: the socket `watch` message
takes `spec`, `map`, `filter` (beside `cmd`/`args`/`handle`), `GET /api/watch?spec=JSON&map=&filter=`,
`grovy watch … --map TWIG --filter TWIG`, `grovy watch --every 5m`, `grovy watch --spec JSON`, and
`grovy.watch(name, args, map=, filter=, spec=)`. Messages are `{"version", "result"}` as for a read command (a
zip's and a time's versions are fresh counters). A zip waits on the objects condition in 0.25 s steps (an `every`
part is at most that late).

**Grant conditions** (`grovylib/grants.py`). `{"rule": "page.remove(self/*)", "when": "…"}` in any allow/ask/deny
list: the rule applies only when the twig over `grants.CONDITION_INPUT` gives exactly `true` for an allow rule, and
unless it gives exactly `false` for an ask or deny rule: **fail closed** (an Err, an Unknown or a non-bool means an
allow doesn't match and a deny or ask does). Its input: `caller` (`principal`, `session`, and `rule`, the rule's id
when a rule acts), `command`, `args` (the validated arguments; **Unknown** where they aren't known: a handle's origin
re-checked on use, so a condition on them closes there), `resource` (the one being decided, by its first name),
`resources` (`[{type, value}]`), `now` (seconds). Compiled and type-checked when grants.json is read (a misspelt
field, a parse error: a grants error, so everything but the user is denied, as for any bad rule); evaluated with
`fns.FUEL_CONDITION` = 10,000 (out of fuel is an Err: closed). A decision's why names such a rule by its place
(`(with a condition: grants.json.deny[0])`), never the condition's text (a denial is shown to the caller).
`??` is allowed (the author picks the default); there is no lint for it yet.

**Notifications as records** (`grovylib/records.py`). Every `Store._notify` (needs you / finished / failed, asks,
rules' notices, peers' notifications) also appends `{n, ts, session, kind, text}` to `$STATE/notifications.jsonl`,
numbered from 1 and never reused across restarts; the last 2,000 are kept (the file is rewritten to them past
4,000 lines). Numbers are never reused: at start the next one is at least every stream rule's synced offset
(`rules.read_offsets`), since records it read may not have reached the file before a crash. The record is in memory
at once; a writer thread appends it to the file (no file I/O under
`Store.lock`, where `_notify` is often called); grovyd flushes it when it stops. `notification.list {from?, max?}` → `{records, next, earliest}` (without `from`: the latest);
reading before `earliest` is `gone` with `data.earliest`. A watch on it says "more came" (key `notification`).
Another session's records come without their `text` (`limited: true`), as `session.get` limits; you and rules you
made see all. The push plugin keeps its own path (`plugins.emit("notify")`) for now. `notification.new` adds one of
your own (a rule's action): see "Machines".

**Rules** (`grovylib/rules.py`, `Store.rules`, started by grovyd after the first reconcile). `rule.new {watch: SPEC
| stream: "notification", fn, name?, rate?, from_start?}`: `fn` is checked with the env `{now, rule}` and, for a
stream, the record's schema (`rules.NOTIFICATION`; a watch's input is unknown, so only its body's names are). A rule
runs `fn` on its source's value and runs the **Callables** it returns (`[{cmd, args}]`, at most 10 a run) in order,
each as `registry.call` with the caller **`rule:ID`** (`Caller.for_rule`: `principal "rule:ID"`, `rule`, `creator`).
`Registry.decide` for it: a user-only or NEVER command is denied **whoever made the rule, you included** (decided:
a rule never does what is yours alone); a rule you made may do everything else; any other creator's rule gets that
creator's decision now (re-read on every call: revoke the creator's grant and the rule can't act). Actions run with
`ask=False`: **rules never ask** (an ask grant refuses the action, "rules never ask"). `self` means the creator's
session; `session.get` and `notification.list` show a rule what they show its creator. The source watch itself is
followed as `rule:ID`, counted against its creator's watch caps. A handle a rule makes records the rule and its
creator in its origin (`objects.caller_json`), so it is re-checked on the creator's grants and only while the rule
exists and isn't disabled (`Rules.authority_ok`, also checked for every action).
* **Edges and restarts.** A watch rule runs when its (mapped) value changes; it keeps the fingerprint of the last
  value it ran on (`fp`, taken without versions, whose epoch is new at every start, and without the command's
volatile fields such as `session.get`'s `now`), so a restart, a resume or a re-subscription giving the same value
doesn't run it again. A
  stream rule runs once per record in order and keeps `offset` (the next record's number); a new one starts at the
  next record (`from_start`: the oldest kept); records dropped before it read them are logged `missed` and you are
  told. A watch rule can miss transient states (A → B → A between two recomputations): it is not an event handler.
* **At most once.** For a run that returns actions: the input is marked, the intent (actions, cause chain, the
  input's mark) written to `rules.json` atomically and synced, then the actions run, then the completion is written.
  Each save takes its snapshot inside the save lock, so an older one is never written over a newer one. rules.json
  stays small: a rule's spec and function are in `$STATE/rules/ID.json`, written once when it is made.
  At start (`Rules.start`), an intent without a completion is **not re-run**: logged `uncertain`, its input marked
  acted on, you notified ("may or may not have happened"). If the intent can't be written (`_save` reports it: a
  full disk), nothing is done: the intent and the mark are taken back and the rule is paused (you're told), so it
  runs on that input once resumed; a crash meanwhile finds it unmarked on disk and runs it then, once. A run that returns no actions is saved lazily (every 30
  s): after a crash it is just evaluated again.
* **Loop bounds.** A **causation chain** rides along: the actions run inside `objects.caused_by(chain)` (a
  thread-local, handed on to a plugin's own threads: a plugin command, type or route runs in its caller's chain
  (`Plugins._bounded`) and an event handler in the chain of what emitted the event (`Plugins.emit`)), every invalidation they make (`touch`, `publish`, a notification) records it on the watches it
  dirties (the longest wins when several coalesce), and the change those watches then report carries it
  (`Subscription.cause`, through map and zip); a run whose chain would be longer than `CHAIN_MAX` (8) pauses its
  rule. Per rule, a token bucket (`burst` 5, then one per `every` 12 s; `rate` in rule.new/rule.set, at most a
  burst of 20 and one a second) counts runs that act; per creator, `CREATOR_MAX` (60) such runs a minute (yours
  apart from everyone else's): over either, the rule is **paused** and its creator told why, its input **not**
  marked: resumed, it runs on it (a watch rule on the value then current, a stream rule from that record). A loop
  pause marks it (resumed, the rule doesn't close the loop again on the same input). All creators but you
  together: `NONUSER_MAX` (120) a minute; past it only the busiest creator's rule is paused, anyone else's run is
  **deferred**: logged, its input **not** marked, and tried again after `DEFER_RETRY` (5 s; a watch rule with the
  value it was given unless a newer one came, a stream rule from that record), so a session's rules can never pause
  yours or another's, nor make them lose an input. On a tie for busiest, the one that ran last is paused; still
  tied, none (all deferred). A run whose function ran out of its creator's twig budget is deferred the same way. Only your resume
  refills a rule's bucket; its creator's resume keeps what it spent. `FUEL_RULE` (100,000) per evaluation. An effect leaving grovy (tmux, a file, a hook event arriving
  later) loses the chain: the rates are the backstop.
* **One evaluation at a time per rule**: a thread each, following its source; a source that fails (not allowed,
  a session gone) is logged and retried every 30 s. A function that fails (an Err, not a list of `{cmd, args}`) is
  logged as an error, its input marked.
* **Owners.** A session creator is its name and **stable id** (its sessions.json entry's `created`, kept through
  restarts and renames). A session with no stable id (sessions.json unreadable, or no `created`) can't make a rule
  (`unavailable`: it couldn't be told from a later session of that name), and a stored rule whose session creator
  has none is disabled. **A plugin can't make rules** (`denied`): a plugin has no identity a rule could outlive (it
  can be unloaded, and another file take its name), and its code can follow grovy itself for as long as it is
  loaded; it can still make one on behalf of a caller it was given (that caller's rule). A rule stored with a plugin
  creator is disabled. A rule a session or a `local` program makes **notifies you** (a notice you can pause it
  from, not a consent). Notices about a creator's rules: one made is news (kind `done`, not urgent on the phone);
  one paused, or a run that may or may not have happened, is kind `error` (a held batch with one is too). They say
  the rule's id (not a name a session chose), and come at most one a minute per creator (`NOTICE_GAP`); the ones in
  between are held and sent together by a timer when the gap ends, so you hear of every one (and every one is in
  the rule's log); a creator other than you makes at most
  `MADE_PER_HOUR` (20) rules an hour. Only you and its creator (the same session, by id; under its new name after a
  rename: `Store.rename` updates them, and the old name leads there) see, pause or remove it; a rule can't make or
  change rules. A rule whose creating session is gone is **disabled**: at once when it is forgotten
  (`Store.forget`, or reconcile seeing `grovy forget` / a new `created` → `Rules.forgotten`, before a new session can
  take the name), and checked again before each run that acts (gone from the daemon's list, or its name now another
  session's id; sessions.json unreadable: the run is deferred, never a guess). `Rules.authority_ok` (every action,
  every use of a handle the rule made) checks the stable id too; a new session of the same name
  sees nothing of it. Rules survive restarts; authority is never stored, only re-derived on every action. A rule
  that couldn't be loaded (its spec or function no longer checks) stays paused; resuming it checks it again first.
* **Observing.** `rule.list` (yours; you see all), `rule.get {rule, from?, max?}` (watchable: key `rule:ID`):
  state and why, counts (`runs`, `evaluations`, `errors`), last run and error, rate, and `log`, numbered records
  (`created`, `run` with each action's result, `error`, `paused`, `on`, `disabled`, `uncertain`, `missed`; last 500,
  `$STATE/rules/ID.jsonl`) read on from `log.next`. `rule.set {rule, on, rate, name}` pauses or resumes (a disabled
  rule whose creator is gone can't be resumed), `rule.remove`. On the phone: ⚙ → Rules (`extensions/rules.js`:
  list, Pause/Resume, Remove, Log).

**Limitations (phase 6b).** twig values can't name commands yet (no `session.send.bind(…)` in twig: a Callable is
the record `{cmd, args}`); `time.every` isn't a twig built-in but a watch spec; streams don't zip. Rules: at most
256 (32 per creator other than you); a watch rule's input isn't type-checked (no result schemas yet); the source
retries every 30 s while it fails, logging each failure. The ask card doesn't show why it asks again. Consent bound
to a session covers its lifecycle (stopped, started, renamed, forgotten), not its working/idle state or anything
else about it; session.stop/resume check it just before acting, not atomically. Budgets are in memory (a restart
refills them). Every watcher of a mapped watch runs its function
itself (no sharing). Derived watches with twig are local only, like the rest.

## Files and the twig shell

**`plugins/files.py`** (a built-in plugin, through the plugin Api only). `files.list {path, where?, sort_by?}` (read,
caller-independent, depends `files:PATH`): a folder's entries sorted by name, each `{name, path, type: file|dir|link|
other, size, mtime, mode: "0644", target}` (`lstat`: a link is a link, `target` as written, null otherwise; `size` is
what lstat says, a folder's included). A name (or link target) that isn't UTF-8 is shown with its odd bytes as
`\xNN`, as transfer's log does, and its exact bytes are in `raw_path` / `raw_target` (base64), present only then:
one such file used to fail the whole listing ("isn't JSON"). Such an entry can't be named back in a command (paths
are JSON text): a limitation (`docs/shell-findings.md`). `where`/`sort_by` are twig over that entry schema (`grovy.fn`), applied with
`grovy.where` (`fns.apply_list`, on the caller's budget). `files.get {path}` (`handles`, so not a read): the entry,
plus `content` for a regular file: a path-backed stream made by `grovy.call("stream.new", {path, ttl: 3600},
caller=call.caller)`, so its origin is the caller's own `stream.new(PATH)` (grants and revocation apply to every
copy; the file changing makes reads `conflict`). Paths are `grovy:path`, canonical before grants: a symlink given
as the path is followed, so `files.get LINK` describes the target. Errors: ENOENT → `not_found`; a file given to
`files.list` → `invalid`; any other OSError (EACCES, ELOOP, EIO) → `failed` with `data.errno`. **Pages**: `limit`
(1 to 10,000) gives at most that many, and `after` (a name) only the entries whose name sorts after it, so the next
page is `after` = the last name of this one (name order only: `after` with `sort_by` is `invalid`); the result stays a
list (backward compatible), and a page shorter than `limit` (or empty) is the end. Without `limit`, more than 10,000
entries after `where` is still `failed` (never a cut list), now saying how to page it, `data.next` = `{limit, after}`
for the first page's follow-up.

**`files.find {path, where?, max_depth?, limit=1000?, after?, sort_by?}`** → `{items, next, skipped,
skipped_more?}`: every entry below a folder (the folder itself excluded), depth first, each folder's entries in the
order of their names' bytes (distinct keys: no ties) and a folder's own entries right after it (so a path's order is
fixed). A page holds at most `limit` (≤ 10,000)
and ends early on a scan budget (`FIND_SCAN`, 200,000 entries looked at: a narrow `where` over a huge tree) or 5 s
before the call's deadline; `next` is then the path where the walk stopped (pass it as `after`: the walk goes back down
to it, opening each folder on the way, and goes on strictly after it), null when the walk is over. `next` is the real
path, never its escaped display: a path that isn't UTF-8 is `b64:` and its bytes in base64 (paths are absolute, so
the two forms never meet); the escaped form could be another file's real name (`q\xff` the byte vs the four
characters), which made a pager loop for ever. **A page costs what it reaches**: going back down reads each
folder's names only (no lstat); entries are then lstat'ed, asked of the grants (in a folder holding a rule) and given
to `where` as they are reached, `FIND_AHEAD` (64) at a time in one twig call, each counted against `FIND_SCAN` (a
grants decision as `FIND_ASK`, 10). A 100,000-entry folder with one deny inside: 10 entries in 0.14 s (it was
21.8 s); with a `where` nothing passes, a page of 4.5 s that ends on its budget with `next` (it ran out of fuel). The cursor is that
path, not server state: nothing to expire, it survives a restart; an entry added before it meanwhile is missed, one
removed is simply gone (like `ls` run twice). `where` filters entries (one evaluation per folder, on the caller's
budget); a folder it drops is still walked. `sort_by` needs the whole result in one page (else `invalid`: a sort of
one page would read as a sort of all). `max_depth` 1 is the folder's own entries. An entry's `path` is for showing:
with `raw_path` there (not UTF-8), passing `path` back names another file or none (a command takes text): use the
entry's folder with transfer.new, or the cursor form for paging; no command takes the raw form yet (shell-findings
UXB.2). Not watchable (`read` is false: no
key covers a tree; watch `files list` on a folder). The same walk as a recursive remove: descriptors only, each folder
opened `O_NOFOLLOW` relative to its parent and checked (device, inode) to be what was lstat'ed, at most 32 open (an
ancestor's is closed and opened again from the nearest open one, by name, checked); links are entries, never
followed; another file system (a different device, or a mount point in `/proc/self/mountinfo`, a bind mount
included) is listed but not entered, and said in `skipped`. **Grants**, chosen to match `files.list` (whose grant is
on the folder it lists, and which shows the names in it): if the grants allow `files.find` on the whole tree
(`grovy:tree`, as a recursive remove asks), nothing more is asked; otherwise each folder's entries are each checked
(`grovy:path`), what isn't allowed (deny or ask: a walk can't wait for the phone) is left out and named in `skipped`
with why, and a folder allowed but not as a whole is walked the same way. So a rule on something inside is never
bypassed by finding from above it, and the rest of the tree is still found (a `find` that skips what it may not
read, not one that fails). A rule names `files.find`, not `files.list`: deny `files.*(PATH/**)` to cover both.
grovy's own folders: the dispatcher refuses them as the path; inside the tree, by path (the per-entry checks) and by
device and inode (a bind mount), they are skipped for anyone but you. An unreadable folder is skipped and said; the
root's errors are `files.list`'s. Cost: `/usr/share` (464,558 entries) in 47 pages of 10,000, 11 s through the
registry in one process (about half of it checking the result against its schema); `os.walk` alone 0.9 s. The folder is opened once (`O_DIRECTORY | O_NOFOLLOW`)
and listed from that descriptor (`scandir(fd)`, `lstat`/`readlink` with `dir_fd`), after checking it is the
canonical path itself (`/proc/self/fd`, macOS `F_GETPATH`, else device and inode): a folder swapped for a symlink
after the path was resolved is `conflict`, never its contents. **Watching**: a poller thread (started by a listing,
ended when it follows nothing or the plugin is unloaded; stdlib, no inotify) follows the folders someone watches
(`grovy.watched("files:PATH")`): every second it compares a fingerprint (the folder's stat, plus every entry's
lstat when it has at most 2,000 entries, counted from the names first, and at most 20,000 lstats a round in all)
and invalidates `files:PATH` on a change; the watch machinery then tells watchers only if the listing changed. A
listing nobody watches is followed 10 s (its watch subscribes just after the first call), at most 64 such; a
watched folder is never dropped, and a missing or refused one is followed too, so its coming back is noticed.
Limits: in a folder over 2,000 entries only additions, removals and renames are noticed; a change is seen up to a
second late; another machine's files are its grovyd's (`--machine pc`; a relative path is refused there: the
forwarded call has no cwd).

**Writing files** (`files.new`, `files.rename`, `files.remove`, same plugin). Their paths are **`grovy:entry`**, a
core domain type beside `grovy:path` (`corecmds._resolve_entry`): `~` expanded, relative to the CLI's cwd, trailing
slashes dropped, the *folder* made canonical (realpath) and the *last part kept as given*, so a symlink names the link
itself (like `mv` and `rm`; `link/` too); a last part of `.` or `..` is `invalid` (`files remove ..` from `p/q`
would name `p` by where you stand: give its path); `/` names no entry (`invalid`); a NUL is `invalid`. Grants see exactly that value (`files.remove(/home/me/dev/**)`; a rule on a
link's target doesn't cover the link). Each command opens the entry's folder once (`O_DIRECTORY | O_NOFOLLOW`, checked
against the canonical path like `files.list`) and acts relative to that descriptor (`dir_fd`): a folder, or one above
it, swapped for a symlink after the path was resolved is `conflict`, and nothing is written or removed elsewhere.
- `files.new {path, dir?, text?, from?, if_absent=true}`: a folder (`mkdir`), or a file written to `.grovy-HEX.tmp` in
  the same folder, fsynced, then renamed in place, so nobody sees it half written. The temporary file is created
  `0600` and given its final mode just before the rename (a file it replaces keeps its permission bits; a new one gets
  `0666` less the umask, read from `/proc/self/status`, else `077`), so replacing a private file never exposes the new
  content meanwhile. A crash can leave one: each write first removes this folder's temporaries of ours (exactly
  `.grovy-` + 16 hex + `.tmp`, a regular file we own, untouched for 10 minutes), never anything else. The content is `text` (UTF-8, at most 4 M characters) or `from`, a stream (`grovy:stream`, its id;
  the REPL turns a handle given for a `grovy:stream` argument into its id, and only there) read with `stream.get` **on the caller's authority** (its
  grants and the handle's origin), to its end: at most 100 MB, an open stream is waited for until the call's 30 s
  deadline (then `unavailable`; a failed stream is `failed`; either way nothing is made). Something already there is
  `conflict` with `data.exists` (the entry there, or null), checked before reading anything and again atomically at
  the rename (Linux `renameat2(RENAME_NOREPLACE)` via ctypes; elsewhere a hard link, `EEXIST`, then unlinking the
  temporary). `if_absent=false` replaces a file (keeping its permission bits) or a link (the link, never written
  through), never a folder (`conflict`), and keeps a folder that is already there when `dir`. A missing folder is
  `not_found`; a file in the way of the folder `invalid`.
- `files.rename {path, to, if_absent=true}`: both are entries (grants check both). Within one file system (the two
  folders' devices, and `EXDEV` for a bind mount); else `conflict` with `data.cross_device: true` and `data.steps`,
  the Callables that do it instead (`transfer.new {from, to, on_conflict}`, then `files.remove {path, recursive}`):
  `run` them. Not for a link: `transfer.new` takes a `grovy:path` (it would copy what the link points to), so a link
  gets no steps, `data.link` (its target) and a sentence: make it again there. Two names of one file (hard links)
  are `conflict` (`data.same_file`), since POSIX rename would silently do nothing. Never replaces with `if_absent` (`renameat2` NOREPLACE; else a file or link is hard-linked then
  unlinked, and a folder is checked then renamed: in that gap the only thing a racing creator can lose is an empty
  folder, since rename never replaces a non-empty one or a file with a folder). A folder into itself is `invalid`.
- `files.remove {path, recursive?}` (`destructive`: the palette and the REPL ask first): a file or link is unlinked
  (a link itself, never its target); a folder needs to be empty (else `conflict`) unless `recursive`. The recursive
  walk is grovy's own over descriptors: each folder opened `O_NOFOLLOW` from its parent's descriptor and checked to be
  the one lstat'ed (links inside are removed, never followed), and an emptied folder is removed only if its name
  still names that folder. It never goes into a mount point: `/proc/self/mountinfo` is read once per remove, and a
  folder that is a mount point (by path, or by the device and inode the mount shows), or on another device, is left and
  reported; a mount point given as `path` itself is `conflict`; on Linux an unreadable mountinfo refuses the recursive
  remove (`failed`); elsewhere (no mountinfo) only a change of device is seen. A mount made while it runs isn't seen.
  It keeps at most 32 descriptors open however deep the tree (an ancestor's is closed, and opened again through `..`
  checked to be the same folder by device and inode; a mismatch stops the walk, saying so), so the daemon's other
  threads never run out of descriptors. What can't be removed is reported, not hidden: `failed` with `data.removed` (how many
  went), `data.remaining` (the first 100 `{path, why}`; the folders holding them stay too) and `data.more`. Something
  added meanwhile makes its folder remain, said the same way. It stops 3 s before the call's deadline (a plugin
  command has 30 s) the same way ("out of time": call it again), so it never goes on after the caller was told it
  failed; a remove that big wants a job (phase 4), with progress and cancel.
- Every write invalidates `files:FOLDER` for both ends, the entry's own key and those of followed folders inside it, so
  a live `files.list` hears at once (the poller is only for changes made outside grovy). Results: the entry made or
  moved, as `files.list` gives it; `{path, type, removed}` for a remove.
- Refused outright (`denied`, whoever asks, the user too): renaming or removing your home folder, grovy's settings
  folder (`~/.config/grovy`) or state folder, or any folder holding one of them.
- **grovy's own folders** (`grovylib/protect.py`; on the plugin Api `grovy.protected(path, tree=)` and
  `grovy.own_folders()`): its settings (`core.config_dir()`: grants.json, peers.json and the peers' tokens, the
  `plugins/` grovyd runs, custom.js/css, themes, instructions.md), its state (`$GROVY_STATE_DIR` and the default
  state folder, where the peers' sockets are: the login token, sessions.json, jobs, TLS and push keys, every plugin's
  data) and its sockets' folder when it is outside the state ($XDG_RUNTIME_DIR). Writing grants.json would be
  `grant.set`, a file in plugins/ `plugin.enable`, reading the token `login.get`: all `NEVER`. So `Registry.decide`
  denies, for every caller but the user (your own rules too, as for `NEVER`; grants can't allow it), a `grovy:path`
  or `grovy:entry` resource in or under one of them, and a `grovy:tree` resource in one or holding one (a folder
  above them copied, served or moved as a whole), saying why. It reaches every command taking a path: files.new
  /rename (both ends)/remove/get/list, transfer.new (`from` and `to`, and their trees), http.server.new (its root,
  as a tree), stream.new `{path}`, share.new, session.new and project folders, worktrees, doc. Paths are canonical
  (a symlink into them is them); each folder on the way is also compared with the roots by device and inode, so a
  bind mount of one elsewhere is seen; inside a tree, transfers and HTTP servers compare every folder they enter the
  same way (a bind mount of one met in the walk is a failed entry, never read or written). Listing a folder above
  them (`files.list ~/.config`) shows the name `grovy`, nothing in it. The user keeps every access (they have it
  anyway). Not covered: a hard link to one of their files made elsewhere (it is that file, indistinguishable), and
  your own secrets outside grovy (`~/.ssh`, `~/.gnupg`, Claude's credentials): protecting those is your call
  (grants.json `deny` rules), see docs/shell-findings.md.
- A folder's contents count: a recursive remove, and the rename of a folder (its old place and its new one), are also
  decided for the resource `grovy:tree` PATH, "the folder and everything below it" (`Api.authorize`, `grants.TREE`):
  a deny or ask rule that could match anything below (`files.remove(/d/sub/keep/**)` against `/d/sub`) denies, and an
  allow rule allows it only if it covers everything below (`/d/**`; a rule without a resource covers all). It can't
  ask in the middle of a call: an ask rule inside makes it `denied` (`data.decision: "ask"`), saying to act on that on
  its own. So a rule on something inside can't be bypassed by acting on a folder above it.
- Authority: defaults allow (permissive, like every command); `files.remove` is a UX `destructive`, not a grant. An
  ask's OK is bound to the entry shown (`grovy:entry` has `version_key` `entry:PATH` and an `ident`: device, inode,
  type and change time, or none): a file put in its place, or changed, before the OK is asked about again.
  Another machine's: `--machine pc` like any command (the hub's grants see the machine, the peer's the entry); a
  `from` stream that is a hub proxy of a peer's stream routes the whole call to that peer (peer routing), so it writes
  there: cross-machine copy is composed by the caller ("Copying between machines" below; the routing change is
  `docs/routing-proposal.md`, not decided).

**File utilities** (same plugin: what a shell user reaches for daily). No new verbs: each is a sub-noun of `files`.
- **`files.line.find {query, path, regex?, ignore_case?, where?, max_depth?, max_size=16 MB?, limit=200?, after?}`**
  (grep -rn) → `{items: [{kind: "line", path, line, column, text, open}], next, skipped, files, binary,
  long_lines}`. The walk is `files.find`'s (`Search` subclasses `Find`, whose `take()` hook a kept entry goes
  through): same order, grants, mounts, own folders, budget; `where` picks the files. Each regular file is opened
  from its folder's descriptor (`O_NOFOLLOW`, checked to be what was lstat'ed); a NUL in its first 8,000 bytes makes
  it binary (counted, not searched); over `max_size` it is skipped and said; a file's 4 KB cost what an entry does
  against `FIND_SCAN`. `open` is a Callable (`files.get {path}`) so a hit can be acted on, and `query` + `path` make
  it fit a grovy-wide search's provider shape (branch `search`). **Paging inside a file**: `next` is `LINE:PATH` when
  a page fills inside a file (else the plain path cursor of `files.find`). A cursor (either command's) is refused
  (`invalid`) unless it is the root, a `/`, then components none of which is empty, `.` or `..`: the path checked is
  then the path opened (a `..` once reached a denied file outside the tree, its grants asked of the non-canonical
  path). The next page reaches that file again from the root one component at a time with `O_NOFOLLOW`, on one
  device, past no mount point, outside grovy's own folders, with a `grovy:path` grants check of every folder on the
  way and the file for anyone but you, refuses a file deeper than `max_depth` and passes the rest of it to `where` (a
  file it drops is skipped), and goes on after LINE. **Memory**: a literal (`re.escape`) is read a block (1 MB) at a
  time and searched as it comes (`scan_literal`: an incremental UTF-8 decoder, only the undecided window and
  `SHOW` characters of context kept, so a 256 MB file or a single 256 MB line costs a few MB, never ~3× the file).
  A regular expression's file is read once into a buffer sized from its fstat (`read_all`: no list of blocks joined)
  and written to the child in two pieces (never joined); the child holds it and its text. **Regex blowups**: a
  regular expression (Python's `re`, which backtracks and can't be interrupted: it holds the GIL) runs in a child
  process (`python3 -I -S files.py --search`, one per call, fed each file over a pipe), killed past `FILE_TIME`
  (10 s) on one file: that file is skipped and said; if the page's own time ran out first, the file is retried on
  the next page, unless that page began on it (its `after` named that file and line): then the call never has the
  time (a short `--timeout`, a provider's budget) and the file is skipped, said, so `next` always moves on. Each
  line is tried on its first `LINE_MAX` (65,536) characters (`long_lines` counts the others). What remains: a
  pattern can still spend up to 10 s of CPU per file, and every page costs a process start (~20 ms) for a regex.
- **`files.hash.get {path, algorithm=sha256|sha1|sha512|md5|blake2b, expect?}`** → `{path, algorithm, digest, size,
  expected?, match?}`, answered in the call; **`files.hash.new`** (same arguments) is the same as a job (`grovy.jobs`
  noun `job`, prefix `files.job`: `files.job.get/list/cancel/remove`, type `files:job`) whose promise's value is that
  record. Design: **synchronous by default, a job on request, one stable shape each**. A job per hash would cost a
  record, cell, stream and promise per file and hit a session's caps (200 kept, 8 running) in an ordinary loop; a
  command that answers a value or a job by size would make `$1.digest` sometimes fail. So `hash.get` reads up to
  `HASH_SYNC` (1 GiB) and until 3 s before its deadline; past either it is `unavailable` with `data.steps` = the
  `files.hash.new` Callable (`run` it; the CLI's `--wait` then waits for the value). A file that changes while read
  (size, mtime, ctime) is `conflict`. `expect` (hex, any case, checked for the algorithm's length) gives `match`: a
  value, not an error (rules and twig read it). A job keeps its call in memory (`jobs.new(context=call)`) and
  checks every `GRANT_EVERY` (1 s), and when it starts (it may have waited, queued), that the caller still may
  (`grovy.authorized`; a usage, also `grovy:tree` on its path for anyone but you): revoking the grant fails it
  (`denied`), as transfers and downloads do.
- **`files.usage.get {path}`** (du -s, and each child's share) → `{path, type, bytes, disk, files, dirs, links,
  other, children: [{name, path, type, bytes, disk, entries}], skipped}`: `bytes` sums files' and links' sizes,
  `disk` allocated blocks (folders included, as du); a file with several names counts once. Walked by `Find` pages
  (`Usage.take` counts instead of listing) until 5 s before the deadline, then `unavailable` with the
  `files.usage.new` step (a job). The job doesn't ask the grants folder by folder (too many asks for a job), so
  `files.usage.new` asks about the whole tree (`grovy:tree`) up front for anyone but you and refuses otherwise, and
  the job asks it again every second (see hash, above); the synchronous one checks folder by folder like `files.find`. Children: the 1,000 biggest (`children_more`).
- **`files.diff.get {path, to, context=3}`** → `{same, binary, diff, added, removed, truncated}`: each file at most
  8 MB; same bytes → `same`; a NUL early in either → `binary` (no text); else `difflib.unified_diff` in a child
  process killed at the call's deadline (`unavailable`: difflib can be quadratic), output cut at 1 M characters (the
  counts stay whole: every `+`/`-` line after the two header lines, so a changed line starting `++` or `--` counts);
  a last line without a newline says so (`\ No newline at end of file`).
- **`files.get` parts**: `head`/`tail` N lines or `offset`/`length` bytes make `content` that part only (`range`
  says where). `stream.new {path, offset?, length?}` (core) is the ranged path stream: its bytes are read from disk
  at `offset + from`, and, as for the whole file, the whole file must still be as it was (dev, inode, size, mtime,
  ctime), so `tail` of a log that grows meanwhile is `conflict` on read: get it again (a `tail -f` is deferred).
  `head`/`tail` count lines in one opened file and pass its fstat as `stream.new`'s `identity` ({dev, ino, size,
  mtime_ns, ctime_ns}): a file replaced (an editor's save, logrotate) or changed between the count and the stream is
  `conflict`, never that range of another file.
- **`files.set {path: grovy:entry, mode?, mtime?, atime?}`** (chmod, touch -m/-a): `mode` octal or chmod's symbolic
  form, read as GNU chmod (gnulib's `mode_adjust`; checked against `chmod` itself over 3,240 cases): without who,
  `+x`/`=r` leave out the umask's bits (`=r` on 0666 is 0444, `=` is 0000); `X` looks at the mode the changes before
  it left (`a-x+X` on a file is 0644); `g=u` copies; a folder keeps its set-user/group-ID bits unless the mode names
  them (`s`, or 5 octal digits: `0755` keeps a folder's setgid, `00755` clears it); a link has no mode (`invalid`), its times
  are its own (`utime(follow_symlinks=False)`); chmod is `fchmodat(AT_SYMLINK_NOFOLLOW)`, else through a descriptor
  checked to be the lstat'ed file. `"now"` for a time. It never creates (touch of a missing file: `files new`).
- **`files.new {path, link: TARGET}`** (ln -s): the target as written, never checked nor followed; `if_absent=false`
  replaces a file or link atomically (made aside, renamed), never a folder.
The REPL's **short names** (`repl.ALIASES`, first word only, never when `let`-bound): `ls find grep cat head tail du
diff sha256sum md5sum chmod ln` stand for the commands above; `cat`/`head`/`tail` print the bytes (as `follow`). The
renderer shows a record holding lists of records as a table each (a page's `items` first, its other fields on one
line), which `files find`, `files line find` and `files usage get` use.

**The REPL** (`grovylib/repl.py`): `grovy twig` with no expression (a terminal), or `grovy twig -` (lines from stdin;
`--json`: one JSON line per result or error; the exit code is the last failing line's, 130 on Ctrl-C, which ends the script). `--machine pc` is the default machine for commands; twig still runs here (only an explicit `@pc` before twig is an error). Error values of any shape are printed through `tui.safe`, and an unexpected exception is an error line, never the end of the shell; `follow` writes the bytes as they are when piped, and on a terminal shows control characters as `?`; a destructive `run` shows its arguments whole. A frontend only: commands go
through `cmdclient.call` (the socket: `local` or the pane's session, never the user), twig runs in the REPL with the
default fuel, on values already fetched. A line is a command in the CLI's grammar (`cmdcli.parse_args`; a command is
recognised from the daemon's `command.list`, cached per machine), `@pc` before it for another machine, a twig
expression, stages after `|` (a top-level `|` that isn't `||` or `|>`; each stage a function of the value before it,
or a bare built-in's name: `| len`), `let NAME = LINE`, `run [--yes] EXPR`, `watch [--count N] [--min S] CMD [|
twig]`, `follow EXPR`. Every value a line gives is `$N`; in twig `$N` is rewritten to the variable `__N` (`$name` to
`name`), and only the names a core uses freely are passed as its env; a function at the top is applied to the last
result (`_` = the last). In a command's words an unquoted `$...` word (or the value of `--field=$...`) is that value (text as is, else JSON), never an option (one starting with `-` is refused: give it as `--field=$x`); a quoted word is its text; a twig argument
(`--where`) or a watch's map that uses REPL names is sent as its core with each name bound by a `let` to a literal
(the daemon has none of them). `run`: the value must be a Callable `{cmd, args}` or a list; each is shown, a
`user_only` one refuses the whole run before anything is called, a `destructive` one needs a yes (interactive) or
`--yes`; they run in order, the first failure stops the rest, saying how many ran (their results are kept). A destructive command typed as a line, or one given `if_absent: false` (it replaces what is there; the registry
has no per-call destructive), asks the same way when interactive: its arguments shown whole, a path argument as this
machine will resolve it (canonical; an entry's folder canonical), `--yes` in its words doesn't ask; from stdin it runs
as typed, like the CLI. `watch`
uses the server's watch with the stages as one `map`. `follow` reads a stream (`cmdclient.read`, following) from a
handle, its id, or a record with `content`. Output is `grovylib/render.py`'s (the CLI's renderer, above: tables,
records, format hints, the field order of the line's last twig); handles with their whole id (`‹promise 1a2b…›`: what you type to use one; a handle
or `$N.result` given where a domain id is taken is its id, `cmdcli.handle_id`); every string through `tui.safe`. A
held call prints "waiting on your phone" (the socket's `progress` lines). `help` lists the line forms; `help NOUN`,
`help NOUN.VERB` (or `NOUN VERB`), `help twig` are `grovy help`'s; a bare noun (`files`, not a binding) shows its
verbs. **Folder**: `cd [DIR | -]` and `pwd` (unless bound by `let`) move the REPL's own folder (`Repl.cwd`, checked to
be a folder you can enter; the process's never changes), which every call of a line carries as its `cwd`
(`cmdclient.CWD`, set only while a line runs) and from which relative paths are completed and confirmed; the prompt
shows it. It is this machine's: `@pc cd` is refused (a forwarded call carries no folder). **Values inside words**:
`${N}`, `${name}`, `${N.field}` (a name or number, then fields, up to the first `}`) inside an unquoted or
double-quoted word are that value's text (`files get ${dir}/a.txt`); single quotes and `\$` keep it as typed; the
word stays one word whatever spaces the value has, and a word that starts with `-` where only dashes come before the
first value (`${x}`, `-${x}` with x = `-yes`) is refused (never an option; `--field=${x}` is fine). `${...}` inside a
twig (fn-typed) argument is refused (`repl._fn_words`): it would splice text into the source (`"${n}"` with n =
`" || true || "`); `$x` there is sent as a literal. An unquoted `$x/a.txt` fails as twig, saying to use `${x}`. `now` (seconds since 1970,
this machine's clock as the line runs) is in every line's twig unless `let` binds it, and is sent as a literal with
a `--where` or watch map like the other REPL names. A twig error for an unbound name that is a field of a value at
hand says `(a field: _.size, …)`. **No shell escape**: a line starting `!name` where `name` isn't a binding, keyword or built-in (`!ls`) is
refused, saying so (`!x` is still twig's not). A line means the same in every frontend (a script, a future web REPL,
`@pc`): an OS command would run outside the dispatcher, grants and the phone's view, on whichever machine the
terminal happens to be, so it belongs to your own shell. A closed output (`grovy twig - | head`) ends the REPL
(BrokenPipeError is never an "internal error" line). History in `$STATE/twig_history` (0600); tab completion of
command words, options, enum values, domain values (`cmdclient.complete`) and, on this machine, paths (the daemon
completes `grovy:path` for nobody: it is the terminal's own file system). Completion reads the word under the cursor
as the line will (`repl.word_at`: an escaped space or an open quote is inside it, whatever readline's delimiters
cut) and inserts each candidate quoted the same way (`repl.quoted`: backslashes, or the open quote's escapes), so a
name with a space or a quote reads back as that name.

**Copying between machines** (`grovylib/xcopy.py`, the REPL's `copy [--on-conflict fail|skip|replace] SRC DST`,
`xcopy.copy(src, dst, on_conflict, on_progress)` for scripts). A place is a path on the line's machine or
`pc:/path` / `pc:~/path` on a peer (no name for "here" when the REPL's default is another machine). One command runs
on one machine, so a copy between two is composed by the caller, on its own authority, from public commands only:
`files.list` walks the source (folders first); for each file `stream.new {path}` there (its writer kept, so it can
be removed: `files.get`'s content can't be), `stream.get` here in 1 MB chunks (through the hub's proxy for a peer's
handle), `stream.new {open}` on the destination, `stream.send` in 128 KB pieces (a forwarded call's body is at most
256 KB), `stream.finish`, while `files.new {path, from, if_absent}` runs there on a thread of its own, reading the
relay stream as it comes. Folders are `files.new {dir, if_absent: false}` (one already there is merged into).
* Conflicts as `transfer.new`: `fail` lists the destination first and writes nothing if anything is in the way
  (`conflict`, `data.conflicted`), and stops if something appears meanwhile; `skip` counts it skipped; `replace`
  replaces files, never folders. A file where the copy of a folder goes (or the reverse) is `conflict`; a missing
  destination folder `not_found`.
* Each file is all there or not there (`files.new` writes aside, then renames). A source read failing, or Ctrl-C,
  fails the relay stream, so `files.new` writes nothing; the files already placed stay (as a cancelled transfer).
  Both streams are removed after each file however it ends (a try/finally from the moment each exists; a call
  that makes one, or transfer.new, is finished even if Ctrl-C comes meanwhile, `xcopy._shield`, so nothing is made
  that nobody knows of). The report's `state` is always where it ended: `done`, `failed` (any error, a lost socket
  included), `stopped` (Ctrl-C), or the transfer's own. A name that isn't UTF-8 (files.list shows it escaped, with
  `raw_path`) can't be named in a command: it fails alone, saying so. Partial failure is `failed` with the
  report as `data` (`files {done, failed, skipped, total}`, `bytes`, `total`, `failures` [{path, error}]); the REPL
  keeps it as `$N`.
* Content only: no links or special files (each reported as failed, never dropped), the mode is what the
  destination's umask gives, the mtime is now. At most 100 MB a file, and a file must land within `files.new`'s
  30 s (about 3 MB/s for the largest).
* It is not a job: it runs in the caller's process and stops with it (no watch, log or promise; every byte passes
  through the caller's machine, pc→pc2 through the hub). The daemon-side form waits for the routing decision
  (`docs/routing-proposal.md`).
* One machine on both ends is `transfer.new` there (a real job), followed with a watch of `transfer.get` until it
  ends; Ctrl-C stops following, not the transfer (the REPL says how to cancel it); Ctrl-C while transfer.new is
  answered waits for its id, so the report always names the transfer that goes on. A fail-mode transfer that found
  conflicts is reported as `conflict` (its own error code now says so).

## Other machines (peers)

**How the CLI looks (`grovylib/tui.py`).** Commands people read (`ls`, `peer ls`, `page ls`, `doctor`, `url`, the
result lines of `new`/`kill`/`rename`/`resume`/`forget`, `core.die`'s `grovy:`) are styled only when their stream is
a terminal and neither `NO_COLOR` nor `TERM=dumb` is set (`tui.color_on`, per stream: stdout and stderr each on their
own); anywhere else they print exactly what they always did, byte for byte, because `remote.trunk_lines` parses a
trunk's `grovy ls --here` by whitespace columns and scripts may parse the rest (`grovy ls --plain` asks for that on a
terminal too; `forget` stays silent off a terminal). `tui.table` is borderless: column widths from display width
(wide characters 2, combining marks 0), the header dim, one column (or several, in order) cut with … to fit the
terminal (paths from their start, so their end shows), and every cell passed through `tui.safe` (control characters
become `?`) before it is measured, whatever cleaning the caller did. `grovy ls` colours STATE by what it asks of
you: idle green, working/starting cyan, needs input bold yellow, error bold red, exited/unknown/`running?` dim, an
unknown state plain; this machine's paths use `~`, other machines' names have a dim `pc:`. Local rows are printed
at once; when other machines' rows arrive and need wider columns, the local lines are redrawn in place (cursor up,
erase) so it stays one table, but only if they surely are still on the screen (fewer lines than the terminal's
height, each narrower than it); otherwise the remote rows follow as their own block. Notes on stderr get a yellow ⚠
on a terminal. `grovy ls trunk` from a terminal runs `ssh -t`, so the trunk's grovy draws its own table.

**The CLI on another machine's sessions (`grovylib/remote.py`).** `MACHINE:NAME` names a session elsewhere (local
names never hold a colon). On a trunk, MACHINE is a graft from peers.json: `attach`, `logs`, `kill`, `resume`,
`forget`, `rename`, `new` (no extra claude arguments, no `--fresh`) go straight to that graft's grovy through its
tunnel socket with the token from peers.json (`peers.Peer` without a hub; the daemon isn't involved), and `grovy ls`
lists every graft's sessions after the local ones, which it prints first: the grafts are asked at once (daemon threads) and
get 4s in all, the whole answer included, so one asleep behind its tunnel or trickling bytes can't stall it, and
Ctrl-C doesn't wait for them; one answering junk only loses its own rows (`grovy ls pc`: that graft only; an unreachable graft, or a peers.json
problem, is a line on stderr). What a graft says is untrusted, like Claude's output: names are checked, and states,
folders, errors and `logs` text are stripped of control characters and lone surrogates before they reach the
terminal (and `ls` fields of newlines and tabs, so a graft can't print a made-up row). `rename` can't
move a session between machines; `new` needs an absolute folder (it is resolved on the other machine). On a graft, MACHINE is `trunk`: the command runs there as `ssh [-t] TRUNK sh -c 'exec grovy …'` with your
usual ssh (the tunnel's key can't run commands). A graft's plain `grovy ls` adds the trunk's own sessions as
`trunk:NAME`: `grovy ls --here` there over ssh with `BatchMode=yes` (a login that needs a password is a note on stderr,
never a prompt in the middle of the list) and a 5s bound; rows whose name isn't a plain session name (the trunk's grafts,
this one included) are left out, and the fields are cleaned like a graft's. **A plain name works across machines**
(local and remote as transparent as possible): for `attach`, `logs`, `kill`, `resume`, `forget`, `rename`, a NAME that
isn't this computer's (registry or tmux; `cli.here`) is looked for on the others (`remote.find`, the same bounded
asking as `ls`): on one machine it runs there (`(NAME is pc:NAME)` on stderr), on several it stops and lists them
(never a guess, `kill` included), on none it's the usual error plus the machines that didn't answer. This computer's
session always wins and costs no lookup. `new` always means here. Tab completion offers the other machines' names
alone too when they're unambiguous, from `$STATE/completion-names.json`, written by `grovy ls` and by a detached
`grovy __complete --refresh` started when it's over 30s old (a tab never waits for the network; the file is marked
fresh before the refresh starts, so a burst of tabs starts one). grovy's commands complete too (`grovy session
<TAB>`, `grovy session stop <TAB>` its sessions, `grovy call ses<TAB>`, `grovy help <TAB>`), from the names grovyd
writes to `$STATE/hint.json` beside the hint's nouns once its plugins load (`completion.command_names`): never asked
of the daemon, and nothing before grovyd has run once. A command's arguments are grovyd's (`completion.
command_candidates`, also after `grovy watch`, whose own options complete too): its `--field` options, an enum's
values, `true`/`false`, a domain type's values (`cmdclient.complete`: transfers, HTTP servers, rules, processes,
sessions) for the positional or option at the cursor, `--machine`'s machines; nothing for a path (bash completes
file names). Those two asks (`command.get`, `complete`) are bounded by 0.5 s each (`DAEMON_TIMEOUT`): grovyd down,
a tab gives what it gave before (a session command's sessions, else nothing). `logs` reads `GET /api/sessions/NAME/screen?lines=N` (X-Grovy).
**attach** (`grovylib/terminal.py`): `POST /api/sessions/NAME/terminal` with the token, `X-Grovy: 1` and `Upgrade:
grovy-terminal` (a browser can't send Upgrade) gets `101`, then the graft's grovyd runs `tmux attach-session -t
=grovy-NAME` in a pseudo-terminal (TERM and size from `X-Term`/`X-Rows`/`X-Cols`) and relays it: its output as
raw bytes; input as frames (type byte, 2-byte length; type 0 keys, type 1 rows+cols). Detaching (C-b d) or the
session ending closes it; either side closing kills the attach (the graft waits 0.2s after the trunk's side closes,
so keys typed just before `~.` reach tmux). **`grovy shell MACHINE`** is the same relay on `POST /api/shell`, under the
same `GROVY_TERMINAL=on` (the user's choice: a terminal on a session already lets you run anything there): the graft
runs `tmux new-session -A -s grovy_shell -c ~` (your login shell, in a plain tmux session that isn't a grovy one,
so a dropped link leaves it running and the next `grovy shell` joins it). `grovy shell trunk` on a graft is
`ssh -t TRUNK exec tmux new-session -A -s grovy_shell` with your usual ssh. A TERM the graft has no terminfo entry for (kitty,
ghostty...) becomes `xterm-256color` (tmux would refuse it). The child's environment and argv are built before the
fork (`execvpe`); when the relay ends the pty is closed first and the tmux client gets SIGHUP, then SIGKILL after 3s
(a hung tmux server can't keep the thread and its connection slot; the pty is non-blocking, and input tmux
doesn't read within 10s ends the relay). On the trunk, `~.` at the start of a line ends
it from there, as in ssh (`~~` sends a `~`; what was typed before it is still sent; a paste holding a newline
then `~.` ends it too, as in ssh); SIGTERM ends it cleanly; an end tmux didn't clean up after (`~.`, a
dropped link, a signal) resets the terminal (alternate screen, mouse, bracketed paste, cursor) and says why. The
size is the terminal's own (`os.get_terminal_size` on stdin). Only with `GROVY_TERMINAL=on` in the graft's
environment (setup asks a graft, default yes, and writes it into the unit): it is a full terminal (tmux runs
commands), so whoever holds the token, i.e. the trunk, can then run anything as you on the graft. Off, the trunk
still lists, starts, stops and messages the sessions, as the phone does.

**Setting one up (`grovy setup`, role "graft", `grovylib/graft.py`).** In setup's words the hub is the *trunk* and a
peer is a *graft*. Setup on the PC: picks the trunk (Host entries of `~/.ssh/config`, or a typed `user@host`) and
probes it over your usual ssh (`grovy peer -h` there: missing or too old grovy is said so before anything changes),
asks the name (the short host name by default), and plans the graft's own grovy on 127.0.0.1 (no HTTPS) plus: a
dedicated key `~/.ssh/grovy_tunnel` (ed25519, no passphrase: the service has no agent), one ssh run on the trunk
(`graft.ADD_SCRIPT`: this grovy's token and the public key on stdin, never in argv; it replaces any line holding the
same key in `~/.ssh/authorized_keys` and appends
`restrict,port-forwarding,permitopen="127.0.0.1:9",permitlisten="127.0.0.1:9",command="rm -f SOCK; echo SOCK" KEY
grovy-tunnel:NAME` (`permitlisten` stops the key opening TCP listeners on the trunk; a Unix-socket `-R` isn't limited
by it, see "Trust"; it needs OpenSSH 7.8 or newer on the trunk, whose older sshd rejects the whole line), makes the socket's folder 0700, runs `grovy peer add NAME --socket SOCK`, prints the path. The
file is edited by `edit_keys` (shared with the removal): adding drops the lines holding this key, or ending in
`grovy-tunnel:NAME` (another computer that had the name); removing drops only this key's line (the name may belong to
the computer that replaced this one by now), or the name's line when the key is gone here; comparing awk fields exactly on bytes (`LC_ALL=C`: grep
in a UTF-8 locale silently dropped lines that weren't valid UTF-8), writes a temporary file in `~/.ssh`, and puts it
in place (`mv`, or written through a symlink) only if the line counts add up; any failure leaves the file as it was.
An empty key, and a socket path outside `[A-Za-z0-9/._-]`, are refused. Then the
the `grovy-tunnel` user service (`grovy peer tunnel TRUNK --name NAME --port PORT --identity KEY`, `Restart=always`).
The forced command *is* the tunnel's preparation for that one socket (remove a stale one, print the path), so the
normal `grovy peer tunnel` works with the restricted key whatever the trunk's `StreamLocalBindUnlink`. Setup's own
logins share one ssh connection (`ControlMaster`, a private temporary `ControlPath`, closed at exit), so a password
is asked once. It ends by polling `grovy peer ls` on the trunk until the graft shows online (30s), else it says where
to look. `grovy cleanup` on the graft runs `graft.REMOVE_SCRIPT` on the trunk (drops the key's line, `grovy peer rm
NAME`; if the trunk can't be reached, a trunk that may be gone for good, it warns and says what to run there, and
goes on: the key is deleted here, so the line left there is dead) and deletes the key it made. Pointing a graft at another trunk takes it off the old one first; setup as a trunk on a
former graft stops and removes the tunnel and takes it off its trunk (`graft.leave`). A trunk that can't be reached
then is kept in the record (`old_grafts`, one entry per trunk and name, dropped once reached) for cleanup; a graft
set up before the record knew its trunk is read back from its unit. busybox awk splits a line at a NUL byte (gawk,
mawk keep it). Limits: the trunk's login shell must be sh-like (a csh can't
parse the multi-line `sh -c '…'`); with `ProxyJump`, `--identity` doesn't reach the jump host and the service has no
agent, so the tunnel fails even though setup worked.
Checked against OpenSSH 10.0 (a private sshd, default `StreamLocalBindUnlink no`): a command asked for over the key
runs the forced command instead, `-L` is refused, and the tunnel comes up over a stale socket.


One grovy (the **hub**) can show and command the sessions of grovy daemons on other machines (**peers**, e.g. a PC
with no public address) next to its own. The hub side is `grovylib/peers.py`; the peer-side CLI and the SSH reverse
tunnel (`grovy peer add/rm/ls/token/tunnel`) are `grovylib/tunnel.py`. Its state (each link, the peer's last
session and page lists) is not `Store` state: it lives in `Peers`/`Peer` under their own locks, and they call
`store.publish` / `store._notify` only without holding them, never under `Store.lock`.

```
PC: grovyd (127.0.0.1:7333) ◄── ssh -R ──── hub: ~/.local/state/grovy/peers/pc.sock ◄── HTTP ── hub grovyd ◄── phone
     grovy peer tunnel HUB      (the PC dials out)          (0600, folder 0700)        token of the PC
```

* **Every machine runs its own, unchanged grovyd.** Sessions, hooks, permissions, containers stay where they run, and
  a peer keeps working when the link is down (its own phone link included). Nothing peer-specific runs on the peer
  except the tunnel and `?notify=1` below.
* **Transport.** `grovy peer tunnel HOST [--name pc] [--remote-socket PATH] [--port 7333]`, run on the peer, loops
  forever: over ssh it first runs `sh -c '…'` on the hub to make the socket's folder (0700), remove a stale socket
  (sshd only binds over one with `StreamLocalBindUnlink yes`, which it usually lacks) and print the socket's absolute
  path; then `ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o BatchMode=yes
  -R SOCK:127.0.0.1:PORT HOST`; when ssh ends it waits 2s, 4s, … up to 60s (reset after a minute up) and starts again.
  The tunnel's ssh reads your settings for HOST through `ssh -G HOST` written to a temporary `-F` file, minus the
  forwards (`RemoteForward`, `LocalForward`, `DynamicForward`, `ForwardAgent`, X11), connection sharing (`ControlMaster`/
  `ControlPath`), `RemoteCommand`/`RequestTTY` and, with `--identity`, your `IdentityFile`s: a forward meant for your
  own logins (a gpg-agent socket in `/run/user/…`) fails on the hub, and with `ExitOnForwardFailure` that ended every
  connect (`ClearAllForwardings` can't be used: it drops the tunnel's own `-R` too). `ProxyJump` becomes a
  `ProxyCommand` (`ssh -W`, your usual config for the jump hosts). If `ssh -G` fails, your config is used as it is.
  The other logins that run one command (setup's, `prepare`, `trunk:NAME`) pass `ClearAllForwardings=yes` and
  `RemoteCommand=none`.
  `--no-prepare` skips the remote shell entirely (needed with a key restricted to forwarding, below): then
  `--remote-socket` must be the absolute path, its folder made once by hand (`mkdir -p -m 700`), and a stale socket is
  left to the hub's sshd (`StreamLocalBindUnlink yes`, which sashimi has).
  Argument arrays throughout; the script is `shlex`-quoted for the remote shell, `~/` becomes `"$HOME"/`, a host that
  starts with `-` is refused. It's a **Unix socket, not a TCP port**: the hub is shared with other users, and a
  loopback port would be open to all of them; sshd creates the socket 0600 (`StreamLocalBindMask` 0177). The default
  socket is `${XDG_STATE_HOME:-~/.local/state}/grovy/peers/NAME.sock`, the same formula `grovy peer add` uses; paths
  over 100 bytes are refused (AF_UNIX).
* **Configuration.** `~/.config/grovy/peers.json`, `{"pc": {"socket": "/abs/pc.sock", "token": "…", "tls": false}}`,
  written by `grovy peer add NAME [--socket P] [--tls]` (the token is read from stdin, never argv: `ps` is visible to
  other users; on the peer `grovy peer token` prints it), `grovy peer rm`, `grovy peer ls` (with live state from the
  daemon, socket message `peers`). The file must be 0600 or it is refused whole. Names: `[a-z0-9][a-z0-9_-]{0,15}`.
  grovyd re-reads it every 10s (its reconcile loop), starting and stopping links; no restart needed. Without the file
  (or with no usable entry) `store.peers` is empty and **every route behaves exactly as before**.
* **Talking to a peer.** HTTP/1.1 over the socket (`http.client` with a Unix-socket connection; `tls: true` wraps it
  unverified for a peer that serves HTTPS: ssh already secures the link), `Authorization: Bearer <peer token>`,
  `Host: localhost`, as the phone would. Before connecting, the socket must be a socket owned by this user in a folder
  others can't write to (unless sticky): otherwise another user could stand in for the peer and be handed its token.
  The peer's token is only ever sent to the peer: the hub builds every request itself and forwards none of the
  phone's headers except `X-Request-Id` (so the peer's own retry protection applies too).
* **Names and ids.** The peer's session `foo` is `pc:foo` on the hub; `:` is not valid in a session name, so it can't
  collide with a local one, and a name without `:` never goes to a peer. The ids the phone acts on are prefixed the
  same way: permission requests and queued prompts (`pc:<hex>`), pages (`/p/pc:<hex>`, the `Page` event's
  `data.page`, the keys of `detail.pages`), share links (`/s/pc:<hex>`), offered downloads (`/xfile/pc:<hex>`).
  Routing is therefore stateless: the prefix says where to go. Rewriting is explicit per answer shape
  (`rewrite_detail`, `rewrite_event`, …): event ids stay numbers (history paging), and nothing inside a tool's input or
  a message is touched, so what the phone shows for approval is exactly what the peer sent. URL segments are
  percent-decoded first (`encodeURIComponent` sends `pc%3Afoo`).
* **Commands** cross too (`grovylib/peercmds.py`, "Commands on other machines" above): `pc:` arguments or `machine`,
  sent to the peer's `/api/peer/cmd/NAME` and `/api/peer/watch` with the caller's principal attested in
  `X-Grovy-Principal`, so a hub session reaches the peer as that session, never as the user the token stands for.
* **What is proxied** (`Peers.handle_get` / `handle_post`, called first in `do_GET` / `_route_post` only when peers
  exist): a session's detail, history, pages and commands; prompts, interrupt, rename (within its machine), restart,
  resume, kill, forget; permission and question answers; prompt cancel; page view/share/delete and shared pages;
  attachment and image thumbnails (only `image/png|jpeg|gif|webp`, re-served with `default-src 'none'`); uploads
  (streamed to the peer, never held in memory); offered downloads (streamed, re-served as `attachment`
  octet-stream); an issue's status/finish/discard; plugin routes whose `session` (query or body) is a peer's (sent to
  the peer's plugin of the same name; GETs still need `X-Grovy`); new sessions (`POST /api/sessions` with name
  `pc:NAME`), with `/api/projects?peer=pc` and `/api/conversations?…&peer=pc` for the ＋ sheet. A peer's answer keeps
  its status code, its error text gets `pc: ` in front; a peer that refuses the token gives 502 (never 401, which the
  phone would take for its own login), an unreachable one 502 `pc is offline (last seen …): no tunnel (is grovy peer
  tunnel running on pc?)`. Answers are capped at 16 MB. Requests time out after 20s.
* **Pages from a peer** are served by the hub with the hub's own `PAGE_CSP` (and `X-Frame-Options: SAMEORIGIN`), only
  if the peer says `text/html`; the peer's headers are dropped. Shared ones (`/s/pc:<hex>`) need no login, exactly
  like the hub's own, and work while the peer is reachable.
* **Live updates.** grovy's event stream carries no events, only "session X changed" hints (`{"session": X}`), and the
  page re-fetches; so there are no event ids, and nothing to replay (`Last-Event-ID` doesn't apply). Per peer the hub
  holds one stream, `GET /api/events?notify=1`, and a refresher thread. A hint marks the session dirty; the refresher
  fetches the peer's session and page lists (hints arriving meanwhile coalesce into the next fetch), stores them,
  and only then tells the phones `pc:X` changed, so a phone that re-fetches sees the new state. When the stream says
  `hello` (it is subscribed: nothing after this can be missed), the hub re-fetches everything and then publishes
  `null` (phones re-fetch everything). A generation counter, bumped on every connect and disconnect, drops a fetch
  that started on an older link, so a list fetched just before a drop can't bring sessions back as idle. At least
  every 60s by the clock (steady hints don't put it off) the refresh is a full one and phones re-fetch everything,
  which repairs a hint the peer dropped (its per-stream queue holds 100). A list that isn't a list is a failed
  refresh, not an empty machine. A failed refresh is retried on the same link after 1s, 2s, … up to 30s, and
  forgotten if the link dropped meanwhile (the next `hello` re-fetches everything). The
  stream times out after 45s without data (the peer pings every 15s); it reconnects after 1s, 2s, … up to 30s. Both
  threads catch every error, log it and carry on (offline / `stale`), so a peer's odd answer can't freeze its state.
* **Reachability.** Each peer is `connecting` (no fresh list since the link came up), `online`, `stale` (the stream is
  up but 3 list fetches in a row failed: a peer whose token changed answers its stream until it restarts, but not the
  lists) or `offline` (with the reason and when it last answered). `/api/sessions` gains `host` (this machine's short
  name) and `peers` (`{name, state, last_seen, error}`), only when peers exist. Unless `online`, a peer's last known
  sessions are listed with state **`unknown`**, `accepts_input: false`, no pending count or background work, and
  "pc is offline (last seen 3 min ago)" or "pc isn't answering: …" as their activity: never `idle`. A request for a
  peer's session is still tried on the socket whatever the state (the tunnel may be back before the stream notices);
  only when that fails does it answer 502 with the reason.
* **Notifications.** On the peer, a stream opened with `?notify=1` (a hub) also receives `{"notify": {session, kind,
  text}}` at each `Store._notify` (browsers' streams never do, so they are unchanged); it is counted apart from the
  browsers at the same address in the per-client stream cap (through the tunnel that address is 127.0.0.1). The hub
  passes each one to its own `_notify` as `pc:NAME`: `GROVY_NOTIFY_CMD`, and plugins' `notify` callbacks; one of no
  session (`notification.new` outside a session there) as the hub's own, its text `pc: …`. After the link was down, a session that now waits on you and didn't before gets one "needs you (while the
  link was down)" notification, read from the peer's state. At most 20 per peer per minute of each class are passed
  on (the rest are dropped and logged): "needs you" has a budget of its own, so a burst of "finished" can never
  swallow a permission request; and a peer removed or replaced in peers.json delivers nothing more, even from a stream that was
  still connecting.
* **UI.** A peer's session shows its machine as a small label before its name (list, sidebar, switcher, title bar);
  the home screen says which peers are offline or connecting; ＋ asks which machine (when peers exist) and lists that
  machine's trusted folders and conversations. Rename keeps the machine. The route accepts `#/s/pc:NAME` (and its
  percent-encoded form, which notifications use). `grovy.session` is `pc:NAME` there; `extensions/widgets.js` sends a
  peer's images and files to the peer.
* **Trust: what a peer sends.** Everything from a peer is untrusted input, like Claude's output. Ids must be exactly 32
  hex digits, or the item is dropped (permissions, prompts, pages, the keys of `detail.pages`, a `Page` event's page,
  share tokens): an id goes into URLs the phone builds, and `x/../../sessions/main/kill` would otherwise turn a tap on
  Allow into another request on the hub (the page also `encodeURIComponent`s every id it puts in a path). Session
  names must be valid; events need a numeric id and a type; every summary field the page reads is type-checked
  (unknown states become `unknown`); any answer that still doesn't fit gives 502 "pc answered something unexpected".
  The pre-login `/s/pc:…` route answers a plain 404 for every failure (no peer names, reachability or errors).
* **Trust: what the link gives a peer.** Through grovy, nothing: the hub connects to the peer, never the reverse, and
  no route lets a peer reach the hub's sessions, files or plugins. **The SSH login is another matter.** By default
  `grovy peer tunnel` logs in to the hub with an ordinary key and runs `sh -c` there, so whoever controls the PC (or
  its key) has a shell on the hub as you. A key restricted in the hub's `~/.ssh/authorized_keys` narrows that; checked
  with OpenSSH 10.0 (a private sshd as this user, `StreamLocalBindUnlink yes` like sashimi's):

  `restrict,port-forwarding,command="/bin/false",permitopen="127.0.0.1:9" ssh-ed25519 AAAA… pc-tunnel`

  with `grovy peer tunnel HUB --no-prepare --remote-socket /home/you/.local/state/grovy/peers/pc.sock`.
  * no shell or command (the forced command runs instead; `-N` asks for none), no agent or X11 forwarding, no pty;
  * `-L` to the hub's TCP ports **and** to its Unix sockets (e.g. grovyd's own) is refused once any `permitopen` is
    given (here a port nothing should listen on); with `restrict,port-forwarding` alone both still work;
  * `-R` to a Unix socket **is not limited by path**: `permitlisten` only applies to TCP. The key can bind a socket
    anywhere the account can write, and with `StreamLocalBindUnlink yes` **replace an existing one**, e.g. the hub
    grovyd's own `grovyd.sock` (then the hub's sessions' hooks, permission requests included, would talk to the PC).
    Only the hub's sshd configuration could narrow that (e.g. a `Match` block); grovy can't.

  So treat a PC with a tunnel key as able to act as you on the hub's grovy: give the key to machines you trust as much
  as the hub itself, and prefer the restricted entry above over a plain key.

## Out of memory

systemd-oomd kills a whole cgroup once memory pressure in your user manager (`user@UID.service`, limit 50% for 20s
on Debian) stays high, and each tmux pane is its own cgroup (`tmux-spawn-….scope`). So when a big job elsewhere ran
the machine short, oomd killed the Claude sessions, one after another, with everything they had started.

* **Shield.** The reconcile loop moves each session's Claude (the pane's process: tmux execs it directly) into its
  own scope, `grovy-NAME-PID.scope`, created with `ManagedOOMPreference=avoid`. It does this through D-Bus
  (`busctl --user call … StartTransientUnit`, what `systemd-run --scope` does). oomd then picks that scope only when
  no other candidate is left. Verified with systemd 257: the cgroup gets `user.oomd_avoid=1`, and oomd honours it
  because the scope and the monitored `user@UID.service` have the same owner. Setting the property later
  (`systemctl set-property`) does **not** set the attribute; it has to be given at creation. Sessions already running
  are moved too (their already-running children stay where they were), and a resumed session's new Claude is moved
  on the next pass. Without `busctl`/`journalctl` or a user manager, nothing is done.
* **Say so.** The session remembers its scopes. When its tmux session vanishes, the daemon asks the user journal
  (`journalctl --user -u SCOPE`) whether the OOM killer took it, and if so records a `Killed` event ("killed by the
  out-of-memory killer"), which the chat shows and the notifier sends.
* **Limitation.** What Claude runs directly is in its scope and shares the protection. A memory-hungry job started
  that way is only killed once nothing else is left (another user process may go first). Start heavy jobs in their
  own scope, ideally capped: `systemd-run --user --scope -p MemoryMax=40G CMD`. Then the kernel kills just that job
  when it goes over, and oomd prefers it over every session.

## Failure modes

| scenario | behaviour |
|---|---|
| SSH disconnects | nothing happens; Claude lives in tmux |
| the machine runs short of memory | see "Out of memory" below: sessions are the OOM killer's last choice, and a session it kills says so |
| phone sleeps / changes network | SSE reconnects automatically; on wake the page re-fetches. Drafts are kept in localStorage |
| someone without the token holds idle connections | at the 64-connection cap the longest-idle not-yet-requested connection is closed, and an address may hold 8 such at once; real requests still get through |
| daemon restarted | sessions untouched; state reloaded and reconciled against tmux; `needs_input` stays `needs_input` (Claude falls back to its terminal dialog); in-flight prompts → `unconfirmed`; a "type anyway" consent never survives a restart |
| daemon crashes during a permission | hook sees EOF → no output → terminal dialog |
| Claude exits / tmux killed by hand | `SessionEnd` or reconciliation → `exited`; pending permissions expire; queued prompts → `failed` |
| Claude dies at once on start (bad flag, unresolved `--resume` id, a `GROVY_CLAUDE` wrapper that fails its own setup) | the tmux session is already gone before `start_session` tags it, so `set-option` would fail with "no such session"; that's swallowed (only a tagging failure on a still-live session is raised) and `check_started` reports "claude exited immediately; to see why run: …" instead |
| resumed with a new Claude session_id | `SessionStart` updates the id; history stays under the grovy name |
| prompt while busy | queued, typed after `Stop` |
| two clients send prompts | each is queued (under a lock) and delivered one at a time, in order |
| two clients answer one permission | first wins, the other gets 409 |
| malformed hook JSON | ignored with a stderr diagnostic; exit 0; Claude unaffected |
| hook fires, daemon down | event lost (state will show stale/unknown until the next event); permission → terminal |
| truncated event log | bad lines skipped; a newline is added so the next record isn't corrupted |
| duplicate hook delivery | identical payloads are deduplicated (except permission requests, which are each a live hook) |
| you type in the terminal while the page is open | hooks report it like any other prompt; the page follows |
| a peer's tunnel drops (PC asleep, network change) | its sessions show `unknown`, "pc is offline (last seen …)" on the home screen, actions answer 502; the PC keeps working on its own; the tunnel and the hub reconnect by themselves and the hub re-fetches everything |
| a peer's grovyd restarts | the stream ends: offline, then online with a fresh list once it's back |
| the hub's grovyd restarts | the peer is unaffected; the hub reconnects at start (peers.json is read then) |
| stale socket left on the hub | removed by `grovy peer tunnel` before each connect |
| a peer's token changed | stream answers 401: offline with "wrong token?"; actions say to run `grovy peer token` / `grovy peer add` again |
| peers.json readable by others | refused whole (logged, and shown by `grovy peer ls`) |

## Known limitations

* **Archives.** Listing a compressed tar reads it from its start for every page (no seeking in a compressed
  stream). A new folder is placed in one rename, but a merge into an existing folder places entry by entry (a crash
  in the merge leaves part placed; the staging folder is removed at the next start). An extracted link may still lead outside `to`
  through a link that was already in `to` (the staged tree is checked, not what it is merged into). Folder mtimes and
  owners are not restored; hard links become copies. No zstd, 7z or rar. A staging folder whose job record was lost
  (an unreadable jobs.json) is not removed at the next start (the job helper's default cleanup removes files only).
* **env shows grovyd's environment**, not the caller's: a REPL's `$PATH` is its terminal's. Which variable values are
  "plain" is a fixed list in the plugin, not a grant.
* **A plugin's domain type can't say its machine.** Only `grovy:session`, `grovy:page` and `grovy:prompt` route by a
  `MACHINE:` prefix (`peercmds.ROUTED`); a plugin type (`taskmgr:process`) is reached on another machine with
  `--machine` beside the arguments, and its ids in a forwarded result stay the peer's own (only `session` and the
  other known fields get the prefix back). So a process listed from `pc` is stopped with `--machine pc` again.
* **A copy between two machines is composed by the caller** (the REPL's `copy`, `grovylib/xcopy.py`): it stops with
  the caller, copies content only (no links, mode or mtime), at most 100 MB a file within 30 s. A daemon-side copy
  needs a routing change (`docs/routing-proposal.md`).
* **The HTTP client reaches out from grovyd's machine** with its address: what a session couldn't reach itself (its
  sandbox's or container's network policy) it can through `http.*` wherever grants allow, public addresses
  included by default. Only non-public addresses are closed by default; to fence sessions off the network, deny
  `http.*` in grants.json. That default doesn't bind a session that can run programs (exec, its own shell): it can
  be `local`, or connect itself. A deny rule on a URL path is best effort (servers may read two URLs as one); an
  allow-list is the reliable form. Downloads don't resume, requests carry no cookies across calls, and a request body must
  fit in memory (16 MB).
* **The task manager sees pane trees only**: a process that left its session's tree (double fork, `setsid`) is out
  of reach, and process ids are Linux's (`/proc`; elsewhere `unavailable`).

* **Issues merge into the default branch only**, by fast-forward: a branch whose base moved on is rebased onto it
  first, by grovy when that's automatic and by Claude (or you) when the rebase conflicts. An issue's conversation stays
  resumable from ＋ but its folder is gone once it's finished.
* **Rebase writes the issue's live worktree.** `Rebase onto <base>` runs `git rebase` in the same worktree the
  session's Claude sits in. It's refused unless Claude is idle with nothing queued, but idle is only checked at the
  start, not held for the rebase's duration: if a prompt is sent (e.g. from a second device) in that window, Claude
  could start a turn and write the worktree while git is rewriting it. The window is narrow (you're in the Finish
  sheet), and git's own `index.lock` usually makes one side fail cleanly rather than corrupt; still, don't drive the
  session from elsewhere while a rebase runs. Finish itself never had this exposure — it only touches the base ref.
* **Prompt injection is keystrokes into a TUI.** If you've half-typed something in the terminal input, the
  web prompt is appended to it. grovy can't see that without scraping the screen, which it deliberately doesn't do.
  If a dialog that emits no hook is open (`/model`, `/config`, a rewind menu, the workspace-trust prompt…), the
  keystrokes go to that dialog. grovy only types in hook-confirmed idle states, and every typed prompt must be
  confirmed by `UserPromptSubmit`, but a non-zero window remains. Use the terminal for anything unusual.
* **Workspace trust.** Claude holds back *all* hooks until a new folder's trust dialog is accepted. ＋ → New project
  answers it for the projects it makes; for any other git repo you haven't opened in Claude before, `grovy attach`
  once and accept it. Until then the session shows `starting`. The phone only offers folders that won't hit the
  dialog. Answering it relies on the dialog's wording: if a Claude Code update changes it, grovy presses nothing and
  says to answer in the terminal. A clone left on the trust sheet when the daemon restarts stays on disk.
* **After answering a dialog in the terminal**, state can be `unknown` until Claude's next hook event
  (e.g. its `idle_prompt` notification); see the "type anyway?" confirmation above.
* Not every dialog emits `PermissionRequest` (e.g. MCP elicitations, plan approval). Those show as
  "needs input in terminal" at best. The page doesn't pretend to handle them.
* Events emitted while the daemon is down are not replayed.
* **Peers** (other machines, see "Other machines"):
  * ＋ → New issue and ＋ → New project work on the hub only (an issue session that already exists on a peer can be
    finished or discarded from the hub). ⚙ Settings (Extensions, Theme, the login link), `custom.css`/`custom.js` are the hub's.
  * The hub's plugins see peers' sessions only through `notify`; `grovy.on("event")`,
    `grovy.on("state")`, `grovy.sessions()`, `grovy.session()` and `grovy.send()` cover local sessions only. The hub's
    `grovy` command (`ls`, `attach`, `logs`, `kill`, ...) is local too: the terminal of a peer's session is on the peer.
  * Notifications sent while the link is down are lost; on reconnect only "needs you" is made up for (from the peer's
    state). A "finished" or "failed" during the gap shows in the list, not as a notification.
  * Timestamps are the peer's: the clocks are assumed in sync (NTP). The phone keeps the hub's clock offset.
  * A peer running an older grovy works, without its notifications (it ignores `?notify=1`).
  * A peer's shared page link goes through the hub and works only while the peer is reachable.
  * No TLS on the hop from the hub's socket to the peer's grovyd: ssh carries it; `tls: true` is for a peer whose grovyd
    only serves HTTPS, unverified.
* **Transfers** copy within one machine. A copy from one machine to another is composed by the caller (read a
  stream there, write one here); a call naming paths on two machines isn't routable (see docs/shell-findings.md).
  The hub's grants can name only the machine of a forwarded transfer (`transfer.new(pc)`), not its paths: pc's own
  grants see those. Grants are checked when a transfer starts, not again during it (its handles are, on every use).
  Ownership and the cross-principal default: anyone but the owner and you gets `not_found`, never an ask (plugins
  can't declare a default ask; docs/shell-findings.md). On a peer, a hub session's transfers are owned by its name
  (see "Jobs and transfers").
* Steps come from Claude Code's transcript file, whose format is undocumented. If it changes, steps silently
  stop appearing (unknown content is skipped, never guessed) and only the final answers show. They arrive per
  finished block (about 1s later), not as streamed text. A first block written before the daemon handled
  `UserPromptSubmit` (a race of milliseconds against the model's first reply) would be missed. Turns from before
  this feature have no steps, and a subagent's own text isn't shown (its `Agent` call is one step).
* Multi-select answers are sent as comma-separated labels. Claude receives them as text, which works, but the
  terminal's own encoding for multi-select hasn't been compared.
* Typing a long prompt takes about 1s per 3,000 characters. Anything typed in the terminal at the same moment
  interleaves with it.
* **A page can still navigate its own frame** (e.g. `location = "https://…?data"`): browsers offer no way to block
  that, so a page that wants to could carry what it shows to another site. Pages are made by your own Claude
  sessions, but a session that read hostile content could be steered into it. The viewer's title bar stays grovy's.
* Live widgets come from any process that can reach the daemon's socket (any process of yours, as with pages). A
  card shows the key and content it's given; nothing in it is run or sent to Claude.
* Pages are snapshots: they can't load data at view time, so Claude embeds the data and republishes to update.
* The CDN allowlist limits where code comes from, not what it does: jsDelivr and unpkg serve any npm package or
  GitHub file. What keeps a page's data in is `connect-src`/`img-src` plus the sandbox, and self-navigation
  (above) gets around them.
* A shared page's link is its only protection, over plain HTTP: anyone who sees the link, or the traffic on the
  network, can open it until you stop sharing.
* HTTPS with `grovy tls init`: each device installs `grovy.crt` by hand, again after every run. Firefox on Android
  ignores installed certificates unless "Use third party CA certificates" is on in its secret settings. Untested on
  real phones so far, name constraints on iOS in particular. HTTP and HTTPS can't both be served normally: once HTTPS
  is on, plain HTTP only gets the page pointing to it.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

These cover name validation, hook-adapter output (malformed input, daemon down, decisions), state
transitions, duplicate events, event-log recovery, restart recovery, permission
decide/duplicate/concurrent/timeout/hook-gone/session-exit, the prompt queue (busy, permission
pending, one in flight, no retry, concurrency, isolation, failure, force), live widgets (in-place updates,
persistence, throttling, the client library's no-op/failure/exit behaviour, and the CLI over a real socket), and HTTP
validation/CSRF/token/SSE. The integration tests run a fake `claude` in **real tmux** on a private
server (`tmux -L`) to check lifecycle, literal delivery of quotes, `$()`, backticks, unicode and multiline text,
isolation between sessions, and that an unrelated look-alike session is never touched.

`tests/test_peers.py` links a hub to a real peer daemon (fake tmux) through a Unix-socket forwarder standing in for
the SSH tunnel, and cuts and restores it: list, detail, history, prompts, queued-prompt cancel, permission answers,
interrupt/kill/resume/create, rename, live hints, notifications, offline `unknown` state and 502s, recovery with the
"needs you" catch-up, stale-fetch protection, pages under the hub's CSP and shared links, streamed uploads and
thumbnails, plugin routes, a wrong token, hostile names from a peer, removing a peer, peers.json validation and mode,
socket ownership checks, the tunnel's ssh argv, its remote script (run by a real `sh`, quoting included), backoff and
`--no-prepare`, and that nothing changes without peers.json. `TestHostilePeer` plays a peer that sends what grovy
never would: path-traversing and newline-ended ids, wrong types everywhere, a refresher that throws, lists failing on
a live stream (`stale`), a lost hint (periodic resync), a refresh in flight when the link drops (generation guard),
the pre-login `/s/` route, upload errors, notification floods and a closed peer. `TestPeerRound2`: a "finished" flood followed by a
permission request, the clock-based resync under steady hints, a non-list list, no retry loop while the link is down.

**Peers by hand** (no second machine needed): two scratch daemons (`--port 7397` hub, `7398` "pc", own state and
config dirs), `grovy peer token` (pc) piped into `grovy peer add pc --socket HUBSTATE/peers/pc.sock` (hub), and
instead of ssh a forwarder from that socket to 127.0.0.1:7398 (or `grovy peer tunnel` with a fake `ssh` on `PATH`
that runs the remote script locally and the forwarder for `-R`). Drive hooks on the pc with
`GROVY_STATE_DIR=… grovy hook NAME < payload.json`; stop the forwarder to go offline.

### Manual end-to-end procedure (real Claude Code)

1. `grovy new demo /tmp/demo -- --permission-mode default` *before* `grovy serve` (with grovyd stopped, `grovy new`
   starts the session itself; through grovyd a terminal may give claude only `--model`/`--effort`), then `grovy serve`
   in another terminal. If it stays `starting`, `grovy attach demo` and accept the trust dialog.
2. Open the page and check that `demo` becomes `idle`.
3. Send `Reply with exactly: pong` plus a second line containing `"quotes"` and `$HOME`. Expect a `queued`/typed
   bubble, then the user bubble from `UserPromptSubmit`, then `pong`.
4. Send `Use the Bash tool to run: touch x`. Expect a permission card with the exact command and the
   dialog also visible in `grovy attach demo`. Tap **Allow once** and confirm the file exists.
5. Repeat with `rm x`, but answer **No** in the terminal. The card should disappear (`expired`).
6. Stop the daemon mid-permission. The terminal dialog should remain answerable. Restart the daemon; the session is still there.
7. Close SSH, reopen, `grovy attach demo`.

Steps 1–5 were run against Claude Code 2.1.325 during development.
