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
| `tests/` (`test_state`/`perms`/`prompts`/`sessions`/`cli`/`plugins`/`http`/`frontend`.py, `test_peers.py`, `test_trunk.py`; shared bootstrap in `tests/_base.py`) | unit + tmux integration tests (`python3 -m unittest discover -s tests`) |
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
The SessionStart hook adds the widget/page guide (`WIDGET_GUIDE`, about 450 tokens) as `additionalContext`, followed
by the user's own `~/.config/grovy/instructions.md` if there is one (see "Making it yours").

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

**Compression:** text answers (the page, JSON, scripts, SVG) of `GZIP_MIN` bytes or more are gzipped in `Http._send` when
the browser's `Accept-Encoding` allows it, with `Vary: Accept-Encoding`; the compressed index page is kept until a file
it is made from changes. The event stream, downloads and pictures are sent as they are, and so are smaller answers,
`POST /api/login-link` (the token) among them. A hub's requests to its peers don't ask for gzip.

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
name: turning HTTPS off again would lock phones out until they cleared the site's data. Links (`grovy url`, `status`) say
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
| `GROVY_GRAFT`, `GROVY_GRAFT_UI` | unset | `GROVY_GRAFT=1` = a graft: no phone page (the file `graft` in `GROVY_HOME`, written by `grovy setup`, does the same; `0` overrides it; see "Headless graft"); `GROVY_GRAFT_UI=1` turns the page back on (debugging) |
| `GROVY_TRUNK_ONLY` | unset | `1` = a trunk with no sessions of its own, only other machines' (the file `trunk-only` in `GROVY_HOME` does the same; `0` overrides it; see "Trunk-only (gateway)") |
| `GROVY_HOME` | `$XDG_CONFIG_HOME/grovy` → `~/.config/grovy` | your own files: `custom.css`/`custom.js`, `themes/`, `instructions.md`, `plugins/`, `peers.json` (`GROVY_CONFIG_DIR` is the older name; `GROVY_HOME` wins). Passed on to sessions started from it |
| `GROVY_PERMISSION_TIMEOUT` | `600` | seconds a permission waits for the phone (fixed per session at `grovy new`) |
| `GROVY_PERMISSION_TIMEOUT_FALLBACK` | `park` | what a timed-out request does: `park` auto-declines (turn ends, session goes idle, phone stays in control); `terminal` hands it to Claude's terminal dialog (for users at a terminal) |
| `GROVY_CLAUDE` | `claude` | claude executable |
| `GROVY_PROJECTS_DIR` | `~/dev` | where ＋ → New project makes projects |
| `GROVY_NOTIFY_CMD` | unset | command run with a short message on stdin (see below) |
| `GROVY_PUBLIC_URL` | unset | appended to notifications as a link |
| `GROVY_DEBUG` | unset | log HTTP requests |
| `GROVY_WIDGETS` | `1` | `0` = don't tell Claude sessions about widgets and pages (applies to sessions started afterwards) |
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
* **One notification per session** (tag `grovy:NAME`): they stack in the system tray; later news from the same session
  replaces its own. A new one alerts; an update alerts only for news that needs you (input, error), so a finished turn
  that replaces its own is silent. Tapping it opens the session. The badge (`assets/badge-96.png`) is white on
  transparent: Android draws it as a mask.
* Every push shows a notification (browsers count silent ones against the site, and Safari drops the subscription):
  one that finds no new message (an earlier one took it) redraws the newest notification quietly; one that can't reach grovy says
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
  alone), `plan-mode.js` (see "Plan mode"), `widgets.js` (the widget types, see "Widgets") and `help.js` (⚙ → Help: short reading-pane guides to grovy's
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
  off an extension whose daemon plugin stays on (git, push) only hides its page side. Some start off
  (`appearance.DEFAULT_OFF`, now `idle`): switching one on is kept in `extensions-on.json`, and `extensions_off()` is
  stored-off plus default-off minus switched-on. A plugin asks `grovy.extension_on(name)`.
* **Idle** (`extensions/idle.js` + `plugins/idle.py`, off by default on a computer with sessions) auto-stops idle sessions. While the extension is
  on, the plugin looks every 60 s and calls `Store.stop_if_quiet` for each local session (never `pc:` ones), which
  re-checks under `Store.lock`: state `idle`/`error`, no background work, no pending request or question, no prompt in
  flight, quiet for the timeout. It then kills the tmux session like Stop and records an "Idle stop" event. The timeout
  (default 30, 1–1440 min) is `config.json` in the plugin's data dir (home menu → Idle timeout; `grovylib/settings.py`
  reads and writes it too, as `idle.minutes` of `/api/config`: with other machines connected the menu entry opens
  ⚙ → Machines instead, where each machine's switch and timeout are set); an unusable file makes
  the sweep wait, and nothing is stopped until the extension has been on for a whole timeout. Not counted as activity
  (no hook): work Claude scheduled for later, an open terminal. A prompt sent during the kill is cut off.
* **Rewind** (`extensions/rewind.js` + `plugins/rewind.py`) adds a small ⟲ icon after the time and ticks of each message you typed (inside that line, so no extra height; a larger invisible tap area) and a "Rewind to here" item to its right-click menu (`grovy.contextMenu(.., {append: true})`, keeping Copy and Quote). No long press: on touch it selects text. It
  never rewinds in place (Claude Code doesn't re-read a transcript it runs on): `POST /api/x/rewind/fork {session,
  prompt, ts}` reads the session's transcript (`Api.conversation`), finds the record of yours with that text nearest in
  time to `ts` and within two minutes of it (so a repeated "continue" is told apart, and a "yes" from before a `/clear`
  is never mistaken for a later one; tool results, subagent and task prompts are not yours; a prompt
  over 20000 characters, which the event log cuts short, matches by its start), writes the records before it (found again by the message's `uuid` on the second read of the file, since Claude may have rewritten it since the first: if the uuid is gone the answer is 409 "try again", never a cut at some other record; a record without a uuid falls back to its line number) (mode 0600,
  ASCII-escaped, so a lone surrogate in the text can't fail the write; the answer's text is made UTF-8-safe for the same
  reason) as a new conversation (new id in `sessionId` and `session_id`, which Claude writes on most records)
  beside the original, and starts a session on it in the folder the session was *started* in (`start_cwd`, not where
  Claude has `cd`'d since: that is where Claude filed the transcript and what `create` looks the copy up under)
  (`Api.start_session(.., resume=)`, as Continue here does; name `NAME-rw`, `-rw2`... up to `-rw99` (`NAME` cut to 26
  characters): only a "the name .. is taken" answer tries the next one; a `ts` that isn't a finite number is refused). The
  answer is `{name, text}` (the whole message): the page opens the session and puts the text in
  the box (one rewind at a time: a second tap meanwhile does nothing; an answer without a name is an error, not a page).
  Any failure after the copy is written, even an exception, deletes it; the original is never opened for
  writing. **Files are not restored.** Limits: the transcript format is undocumented (a line that isn't JSON is dropped,
  a record of an unexpected shape is not a message of yours; a changed format, a `/command` or a skill, whose transcript
  record is not the text you typed, makes the message "not found"; so does one typed in the terminal while Claude
  worked, which the transcript keeps as a queued-command attachment, not a message), the first message has nothing
  before it (nor does one that only a meta record or a `/model`-style wrapper precedes: `create` lists a conversation
  only with a message of yours in it), over
  200 MB is refused (it is read a line at a time, so only your messages are held in memory, but the route has 30 s),
  the new session keeps the old one's model and "ask before tools" (`start_session(.., like=)`, from its registry
  args) but no other permission mode: it never asks less than the old one, and a session whose folder isn't a listed
  trusted one is refused by `create`. A session of another computer (`pc:NAME`, or any session behind a gateway) works too: `Peers._post` forwards the
  plugin POST (its `session` rewritten to the peer's own name) to that machine's daemon, whose plugin and transcript do
  the work (it needs a grovy with Rewind), and the page opens the answer's name as `MACHINE:NAME`. A session that has ended has none either (`SessionEnd` forgets it): resume it first.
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
    extension puts the session's PR badge and Git its HEAD-vs-`origin/HEAD` chip (wide screens only). It takes no room when every element in it has `hidden` (a `:has`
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
  * `key(combo, run, {label})`: a shortcut; `label` names it in *Settings → Keyboard shortcuts* (else it's listed as
    *Added by an extension*).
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
  * `sessionMark(fn)`: `fn(session)` returns `{text, title?, class?}` for a small span (`.xmark`, plus `class` if it is
    plain words) beside the session's name on its card, home and sidebar alike, or nothing. `on("sessions", fn)`:
    `fn(list)` (a copy) each time the list is drawn, and `redraw()` draws it again (the event comes from `listNodes`, so
    an extension that redraws only when its own data changed can't loop). Unread uses all three.
  * `extension`, `disable`, `extensions`.

  Start-up waits for `DOMContentLoaded`, so everything the extensions register is there for the first paint. A callback
  that throws, and an error while an extension loads, shows an error at the top of the page that stays until tapped.
  The failing callback is skipped. A `send` callback that throws stops that send.
* **`instructions.md`** (up to 16 KB) is appended to what the SessionStart hook tells Claude, after the widget guide
  and even with `GROVY_WIDGETS=0`: for example how to use a widget type `custom.js` adds. It is read at each start,
  resume, `/clear` and `/compact`.
* **`plugins/*.py`** run inside the daemon, loaded once it is serving (restart it to reload; `GROVY_PLUGINS=0` loads
  none, built-in ones included; events in the first moments after a start may not reach them). grovy's own built-in
  plugins (`plugins/*.py` in the grovy folder, such as `git.py`, see "Git") load first, the same way and with the same
  `Api`. A user plugin with the same file name (or the same module name: `a-b.py` for `a_b.py`) replaces the
  built-in one. Until plugins have loaded, `/api/x/...` answers 503 "still loading" (404 only with `GROVY_PLUGINS=0`),
  so a page asking just after a restart can tell "not yet" from "no such plugin". A route of a plugin that isn't
  loaded on that machine answers 404 `{"error": ..., "code": "no-plugin"}`, distinct from a loaded plugin's missing route
  (404 "not found", no code): the extensions (git, github, doc, overleaf) key their "plugin unavailable" state on that
  code, per machine (`grovy.machineOf(session)`), not on the error text. If loading itself fails (not one
  plugin: the loader), it's logged and the routes answer 404, never "still loading" for good. Each defines `setup(grovy)` and uses the `Api`
  it is given (`grovylib/plugins.py`, example in `examples/plugin.py`):
  * `on("event" | "state" | "notify", fn)`.
  * `route("GET" | "POST", path, fn)` for `/api/x/PLUGIN/PATH`. It sits behind the token. POST is checked like the
    rest of the API. A GET also needs an `X-Grovy: 1` header, which `grovy.api` sends and a tapped link or a page's
    navigation can't. Keep GET routes read-only all the same.
  * `command(fn)` (one per plugin): answers `grovy x PLUGIN ...` run inside a session, so a plugin can give the
    session's Claude a verb. `fn(cmd)` gets `cmd.args`, `cmd.session` and `cmd.cwd` (for a relative path) and returns
    the text to print, or `(status, text)`. The CLI forwards it over the daemon's socket; the file-sharing plugin
    (see "File sharing") uses it.
  * `download(path, name=None, session=None)`: offer a file on disk to the phone, returning a `/xfile/TOKEN` URL. The
    file is **not** copied; grovyd serves it straight from `path` (absolute) as a download (see "File sharing"). The
    offers live in a bounded in-memory registry on the plugins host, so they are lost on a restart.
  * `sessions()` and `session(name)`, as copies.
  * `send(session, text)`: the phone's rules, never forced, with a copy as its result.
  * `conversation(session)` (`{id, path, cwd}` of a local session's transcript, `cwd` being the folder it was started
    in, or `None`: nothing said yet, ended, or another computer's) and `start_session(name, folder, resume=None, like=None)`
    (`Store.create`; `like`: a session whose model and "ask before tools" it keeps, other modes are dropped).
  * `projects()`, `start_issue(folder, text, start=, name=, note=)`, `close_issue(name, idle_only=True)`, `issues()`:
    issues owned by the plugin (see "Issues"): started from a given commit, with the plugin's own SessionStart note
    instead of the issue one, tagged with the plugin's name (`issue.tag`), so Finish issue and rebase refuse them and
    only that plugin can close them; `close_issue` refuses, by default, while Claude is mid-turn or waiting on the
    user. The GitHub plugin's review sessions are made this way.
  * `publish()`: tell every open page to fetch the session list again (what a state change does), for a plugin whose own data a page shows beside it (Unread). A no-op on a headless graft.
  * `log()`.

  Isolation:
  * Store only queues the callbacks, with copied arguments, while it holds its lock. One worker thread runs them, so a
    slow or failing plugin never delays hooks, permissions or the page. Past 1000 waiting calls, new ones are dropped
    and logged.
  * Each `setup` runs on its own thread with a 10s deadline. A plugin that fails to import, raises (`SystemExit`
    included) or overruns is skipped whole: nothing it registered stays, and `on`/`route` refuse calls once `setup` is
    over. Two files that map to the same module name (`a-b.py`, `a_b.py`): the second is skipped.
  * A route runs on its own thread with a 30s deadline (504). At most 8 run at once, hung ones included (503), so they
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

**Plan mode.** Claude's `ExitPlanMode` arrives as an ordinary `PermissionRequest` whose input is `{plan}`.
`extensions/plan-mode.js` draws it through `grovy.permission("ExitPlanMode", render)` (`PERM_RENDER` in
`index.html`; `permNode` asks it first, and falls back to the generic card if the renderer throws or the input is
truncated, so Approve is never offered for a plan not shown in full).

* **Reject** takes optional feedback: `decide(pid, "deny", message=...)` (HTTP `{decision:"deny", message}`) passes
  `"The user rejected this from their phone: <message>"` (capped at `perms.MESSAGE_MAX` = 2000 chars) as the deny message,
  and Claude revises the plan (verified with Claude Code 2.1.325). The message is ignored on allow and never turns a
  deny into an approval.
* **Approve** can't be a hook `allow`: verified (2.1.325) that Claude Code still shows its own "ready to execute?" dialog
  afterwards and waits there. So `decide(.., "allow")` is refused (400) for `ExitPlanMode` (the generic card's "Allow
  once", when the extension is off, can't claim a delivered approval), and Approve is `Store.choose_plan`
  (`POST /api/permissions/ID/choose` `{choice: "auto"|"manual"}`). It reads the visible pane (`Store.screen`, like
  the trust dialog in `newproject.accept_trust`), and presses the number of the option whose text says what was chosen
  (`perms.plan_option`: the "Would you like to proceed?" question must be on screen and exactly one option must say
  "use auto mode" / "manually approve edits"; never a fixed digit, since the options differ by version and mode). On
  anything else it presses nothing and answers 409 ("answer it in the terminal"): that also covers a dialog already
  answered in the terminal, so no stray digit reaches Claude's input. The screen is read twice: once outside the lock
  (to refuse early) and again under it right before the key, which must give the same number (a window of one tmux
  call remains between that read and the press). Only for a pending `ExitPlanMode` request of that session, under the
  lock. The press is believed only once the dialog is **seen to go away on two reads in a row**
  (`perms.PLAN_GONE_READS`, polled every 0.2 s outside the lock for up to `perms.PLAN_SETTLE` = 3 s; a read that shows
  the dialog again starts the count over, so a redraw in between isn't an approval): Claude Code's dialogs drop keys
  for a moment after they open, and a dropped key leaves the request pending, the session state untouched and a 409
  ("tap again"). Then it closes the request as no-opinion and sets the session `working` ("plan approved").
  Limitation: "the dialog is gone" is all the screen says. If the key landed on a follow-up dialog, that is taken for
  an approval too (the next hook event corrects the state).
* **A plan answered in the terminal.** Verified (2.1.325): Esc/No ends the hook ("hook went away"), but *approving* the
  dialog (in the terminal or by our key) does **not**, so the request would stay on the phone until the timeout and
  then be "declined". So `_expire_plans` closes a pending `ExitPlanMode` request, as no-opinion, when the **main
  agent** (events carrying `agent_id` are ignored) shows it is past the dialog: a `PostToolUse`, `Stop` or
  `StopFailure` (`perms.PLAN_MOVED_ON`, from `_apply`; not `PreToolUse`, which grovy doesn't register), or a request
  for another tool (`open_permission`). It never approves or denies anything; Claude has already moved on.
  Limitation: nothing closes it until such an event follows (the first tool of an approved plan is still running, or
  it goes straight to waiting for you), so the card can stay until then, or the timeout. Tapping Reject on it then
  reaches a hook Claude no longer waits for. A `PlanChoice` event is logged when Approve presses an option. Limitation: Approve
  depends on the dialog's wording; if Claude Code rewords it, Approve answers 409
  and the plan is approved in the terminal (Reject keeps working). Entering plan mode (Shift+Tab) isn't controlled
  from the phone: no hook reports the mode, so grovy would be guessing.
* **Quoting the plan.** Selecting part of the plan shows the usual "❝ Quote selection" (the card is `.perm`, so it is
  quotable like a message). `quoteInto(text, who, from)` first offers the formatted quote to the `quote` handlers
  (`grovy.on("quote", (block, {text, who, from}) => true | false)`, `ext.on.quote`); `plan-mode.js` takes it when `from`
  is a plan card that isn't being decided, opens that card's reject box and appends just the selected text, `> `-quoted (no "Claude:" line), there (cut to fit
  `MESSAGE_MAX`, so the daemon never silently shortens it). Anything else goes to the message box as before.
* The card's buttons stay disabled while a request is out (`permNode`), re-enabled only if it failed, so a double tap
  can't show "Failed: already…" for a request that went through. The reject feedback is kept in the
  `PermissionResult` event (`message`) and shown in the transcript line ("✕ denied from phone: use a queue").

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
* The prompt-input component: `richBox` plus its chrome — the 📎 attach button (upload + file chips), the ✕ clear button, and Ctrl/Cmd+Enter to submit — is one factory, `promptBox(opts)` in `index.html`, also exposed as `grovy.promptBox` so extensions get the same box. The message box *is* a `promptBox` (`const box = promptBox({els: …})` adopting the composer's existing `#input`/`#attach`/`#clear`/`#file`/`#atts`, so its CSS and the send/steer/stop button, `/` picker, full-screen and per-session drafts stay composer-only chrome around it); the New issue form (`extensions/issues.js`) builds a fresh one. The component owns the paperclip and the cross (shown beside it while there is text), the upload (via an `upload(file)` callback the caller points at its endpoint), the chips with their remove ✕, and `outgoingText()` (the typed text plus `Attached: <path>` lines, the one place that composition lives). An upload that finishes after the list is replaced (the composer switching session) is dropped (a generation counter), replacing the old per-upload `view===target` guard. The shared formatting styles moved from `#input` to a `.rtbox` class every `richBox` carries. The `promptBox` checks in `tests/richbox_check.js` cover it in a real browser.
* Scroll to latest: a round ⌄⌄ button above the composer shows when you're more than 300px from the bottom; it gets a dot when a render brought new events while you were scrolled up (the page sticks to the bottom — on a render and whenever the content grows, e.g. a late-laid-out widget — until you scroll up more than 160px; `stuck` in `index.html`, kept by the scroll handler and a `ResizeObserver` on `#main`: coming within 160px of the bottom sticks, and only a scroll *up* away from it unsticks, so growth landing between our own `scrollTo` and its scroll event can't unstick; opening a session sticks again). Growth within 400ms of a tap in the conversation (a card's "show all", an expander) is not followed, so it stays where it was. Limits: growth outside `#main` (the message box getting taller) is not followed. A new reply no longer scrolls to its first line.
* Selection: the page is `user-select:none` except message text, code, tool input and widgets, so long-pressing a card or button doesn't start a selection. Selecting conversation text shows a "Quote selection" button docked above the message box; it appends the text as `> ` lines to the draft, and user bubbles render `>` lines as a quote block. The rest of a user bubble is markdown, like a reply (`md(text, {widgets: false})`: a ```` ```widget ```` you type stays code), with its time and ticks floated at the end of the last paragraph. Copy is left to the system's menu. A page can't hide or extend that menu on phones (cancelling `contextmenu` on a touch long-press doesn't stop Chrome on Android showing it, tested), so a floating bar of ours only stacked a second menu next to it. Each Claude reply also has Copy (its markdown) and Quote (its rendered text, first 1000 chars). Quotes start with a `> Claude:` or `> You:` line; the bubble shows that as a label, and tapping the quote scrolls to the loaded message containing its first 60 characters (otherwise it says to load earlier messages).
* Attachments: the paperclip inside the text box (always shown; once anything is typed a ✕ that clears the text appears beside it; pasting a picture or file from the clipboard attaches it, unless the clipboard also carries text; in full-screen the paperclip sits beside send) uploads each picked file at once (`POST /api/sessions/NAME/attachments`, raw `application/octet-stream` body, which still forces a CORS preflight; name in `X-Filename`; ≤ `MAX_UPLOAD` 100 MB, streamed to disk). Files go to `grovy.attachments_dir()` = `$TMPDIR/grovy-UID[-hash of a non-default state dir]/attachments/SESSION/DATE-TIME-RAND-NAME` (name sanitised, mode 600, `O_EXCL|O_NOFOLLOW`). The `grovy-UID` folder lives in shared `/tmp`, so `private_dir` refuses to write unless it is a real directory owned by us with mode 700 (no planted symlink or open dir). Each upload prunes files older than 7 days. The message names them as `Attached: /path` lines (bubbles render those as chips); `/` and `!` commands can't carry attachments. Sessions get `permissions.additionalDirectories: [attachments_dir()]` in their `--settings` (verified: Read there is allowed without asking, denied in `-p` without it), so sessions started before this need ⋯ → Update session or will ask permission. Uploaded-but-unsent files are kept per session in the browser with the draft. Pictures (png/jpg/gif/webp) show as thumbnails via `GET /api/attachments/SESSION/FILE` (logged-in only; the name must match what `save_attachment` writes; opened `O_NOFOLLOW`, regular files only, under the same `private_dir` check; `Content-Security-Policy: default-src 'none'`, nosniff). Other files, and files already pruned, show as chips.
* Background work (shells started with `run_in_background`, async subagents): `s["tasks"]` mirrors Claude Code's own
  list. Every `Stop` and `SubagentStop` carries the whole list as `background_tasks` (`[{id, type: shell|subagent,
  status, description, command | agent_type}]`, verified 2.1.325) and replaces ours, keeping when we first saw each
  task and what it last did. Between those, a main `PostToolUse` whose `tool_response` has `backgroundTaskId` (a
  shell) or `isAsync`+`agentId` (a subagent) adds it at once, `SubagentStart` adds/refreshes a subagent (unnamed
  internal agents, `agent_type` "", are skipped), a subagent's `PostToolUse` sets its `last` tool and count (never
  re-adding one the list dropped), and a `<task-notification><task-id>X` or `<agent-message from="X">` prompt
  removes X. In the conversation a task notice is a card (`taskNode`): its `<summary>` with a status dot, and on tap
  the `<result>`, any other tags (`<usage>`'s own tags as `key=value`) and the output file; the ids are hidden. Only
  the tags around the `<result>` are fields (`taskFields`): the report may hold tags of its own, and a report over
  `MAX_FIELD` is cut by `core.clip` so its `<result>` never closes (what was kept shows). A prompt with several
  notices is one card each (`taskNotes`; limitation: only the first one's task leaves the background list, the next
  `Stop` corrects it). One with no `summary`/`status` tag falls back to the plain report view. **A `SubagentStop`
  doesn't mean the subagent is done**: it also fires when the subagent ends a turn to wait on its own background shell, and the same id later fires `SubagentStart` again (verified). Only the list or
  the report ends it. That list holds **background work only** (a foreground subagent, e.g. one of several parallel
  `/code-review` reviewers, is never in it; verified in headless 2.1.335, where its `SubagentStop` carries
  `background_tasks: []`), so a `SubagentStop` replaces ours but keeps the other subagents we saw start, until their own
  `SubagentStop` or the turn's `Stop` (which replaces the list outright). An interrupt sends neither, only the result frame:
  `Store.turn_ended` then drops the subagents not marked `bg` (listed by Claude Code, or launched async), which is what a
  foreground subagent is. Malformed list entries still count (never hide running work); at most `MAX_TASKS`=50 are
  detailed. The list is cleared by `SessionStart` startup/resume and `SessionEnd`, and not shown once exited. The UI
  shows "idle · ● N running" (pill, session list and sidebar: a separate blue mark, the state dot stays green) and a collapsed strip above the message
  box; tapping it lists each task with how long it has run, its command or agent type, and the subagent's last tool.
  `Stop` events also log `background_names`. Limitation: a background shell started by a *paused* subagent can't be
  attributed to it (the list has no owner field).
* Another session's message arrives as a `<cross-session-message from-name="N">` prompt. Like the two above it is not
  drawn as your message: `MACHINE` in `index.html` makes it a collapsed card headed "✉ Message from N"
  (`machineNode`), and the session list says `message from another session` (`tasks.MACHINE_PROMPT`: keep the two in
  step). Limitation: several in one prompt show as one card; the search sheet lists all three as "You".
* "Worked for …" (a row above the reply, where the steps open; tap for the list): `UserPromptSubmit` starts `s["turn"]`; each main-agent `PostToolUse` appends `tool_summary` (tool name + its most telling argument, ≤120 chars; first `TURN_TOOLS`=100 kept, all counted); `Stop` records `worked`, `tools`, `tool_count` and ends the turn. In memory only: a daemon restart mid-turn loses that turn's list. Subagents' tools aren't listed there (they show in the background list).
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
  results and other record types are skipped as steps.
  **Window.** A turn shows its latest `TURN_STEPS`=100 steps (it used to record the first 100 and only count the rest,
  so a long turn looked frozen). Every step is still recorded and logged (`events.jsonl` is append-only and rotates at
  50 MB; a step is ≤ `STEP_TEXT` chars). `steps.window` is the bound on every view: `read_steps` drops a turn's oldest
  `Step`s from the in-memory events as new ones arrive (`HISTORY` is not eaten by one long turn: `steps.trim` runs
  before a step would push a full deque's oldest event out, so one read of more steps than `HISTORY`, or the start-up
  load, which drops a turn's older steps as it reads them, keeps the conversation in memory), `history` ("Load
  earlier") applies it to what it reads from the log, and so does the load at start-up. When `before` cuts a turn in two
  (a mid-turn event is the page's first), `history` counts that turn's steps after the cut and leaves out what they
  already use up of the 100 (`window(after=)`), so the page never shows more than the turn's latest 100. A turn ends at
  `Stop`, `StopFailure`, an `Interrupted` (■ on the phone; the next prompt's steps count from 0 in `tx` too: an Esc typed in
  the terminal leaves no trace, so that turn and the next pool in the window, with no "earlier steps" note) or a `SessionStart`
  that begins a conversation (`steps.turn_end`); an automatic compaction (`source` compact) goes on in the same turn, as `tx` does.
  Interrupting a working TUI turn from the phone also drops `s["turn"]` (no `Stop` will), so the page's turn clock stops. `tx["n"]` counts the turn's steps and `tx["more"]` those beyond the window
  (`n - 100`); it is `summary().steps_more` live and `Stop.steps_more` at the end, and the page heads the turn's steps
  with "N earlier steps not shown" (`earlierNote`). A `state.json` from before keeps working: `n` ≤ 100 and a `more` that
  counted the steps the old cap dropped (the newest) are carried on, so the count stays right, and a missing `open` is `{}`.
  A turn logged before the change with a `Stop.steps_more` lost its *newest* steps, yet reads "N earlier steps not shown"
  (nothing in the log tells the two apart).
  **Running tool calls.** The same read keeps `tx["open"]` = {tool_use id: {id, tool, arg, since}}: a main-conversation
  `tool_use` record opens one (`since` is the record's own `timestamp`, so a restart or a late read doesn't move it), a
  `tool_result` with that `tool_use_id` closes it (a result with no readable id closes nothing), and any main `user`
  record without a result (a new prompt, an interrupt) closes all, except an `isMeta` one (text Claude Code injects, such
  as a skill's body: not a prompt, it may sit between a parallel call's siblings). `Stop` etc. drop `tx`, so nothing
  runs after a turn. `since` is when the call was *written*, so a call that waited for an approval on the phone counts that
  wait too (the page can't tell when it began to run: no `PreToolUse`). Why the transcript and not a hook:
  grovy registers no `PreToolUse` (`perms.PLAN_MOVED_ON`), and `PostToolUse` only says a call ended. Verified (2.1.340: a TUI
  session's transcript, and headless `claude -p`): the `tool_use` record is written before the tool runs, its
  `tool_result` after, both with `timestamp`, in both modes (an SDK session reads the same file). Assumptions: a call is
  "running" only while written and unanswered. A background shell or async subagent is answered at once (its result
  carries the task id), so it is the "N running" list's business, never a running call. A foreground subagent
  (`Task`/`Agent`) is unanswered until it ends, so it counts: the main agent is waiting on it. Parallel calls are each
  open (`MAX_OPEN`=20, a bound of ours, the oldest forgotten beyond that). Subagents' own records are `isSidechain`,
  skipped. Verified 2.1.340 with real runs: four parallel calls are all written before any result, and results follow
  in completion order; a `run_in_background` Bash is answered ~1s later with `backgroundTaskId` (the call is not running);
  a foreground `Agent` is answered only when the subagent ends; a background task finishing during a foreground call
  is a `queue-operation` record, not a `user` one, so it closes nothing; Esc in the TUI during a running tool writes an
  error `tool_result` and then a `[Request interrupted by user for tool use]` user record, and so does the SDK's
  `interrupt` control request; stream-JSON input mode writes the same records as `-p`. Not verified: Claude Code's
  largest parallel batch (20 is a guess), and a crash that kills Claude mid-call (the transcript then has no result:
  the call shows until `Stop`/`SessionEnd` or the next prompt). `summary().running` =
  `[{id, tool, arg, since}]` (only while `working`); `detail()` adds each call's whole input as `full` (Bash: the command;
  other tools `key: value` lines), cut at `TOOL_FULL`=4000 chars with `cut` = its real length (kept in memory only, `Store._full`, never in `state.json`, since a command can hold a secret and that file is rewritten every poll; it follows a rename and goes when the turn ends or the session is forgotten; after a daemon restart mid-call the clock survives but the input is gone): the session list and SSE
  carry none of it, and the `Step` event is unchanged (`arg` ≤120). UI: the turn's clock (`#elapsed`, "turn 106:52") shows for as long as the turn lasts (`s.turn.start`, falling back to
  the last prompt), also while it waits for a request or dialog (then only the clock: no dots, no tool, class `waiting`).
  While a call runs the line starts with that call's own clock ("7:09 · turn 106:52", "3 running, longest 7:09 · turn …"
  for several) and the `#tool` badge names the tool; with none known and silence past `STALL` it adds "· quiet for 2:00".
  Tapping the badge (a button when a call has input; only the pointer tells, so the line never shifts) opens `#runbox` under the line, scrolled
  into view, with each call's input in a scrolling box (labelled with its tool and clock only when several run), "Cut: the first 4000 of N characters" when cut; it closes
  itself when no call runs, and isn't rebuilt while nothing changed.
  Leaving the session (`route()`) hides it, as it does `#typing`. A peer's summary is rebuilt by `peers.rewrite_summary`
  like the rest: `steps_more` a count, `running` at most 20 well-formed calls, whatever the peer sends.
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
* Once Enter is pressed (or the SDK runner has the message) a plain prompt's activity reads "prompt sent, waiting for Claude
  to read it": Claude Code reads a message that arrives mid-turn only at a tool boundary, which can be minutes away in a
  turn running many subagents. It is shown for every sent prompt (grovy can't tell a busy Claude from an idle one at
  that moment), and `UserPromptSubmit` replaces it at once in the usual case.
* **Withdrawing** (`Store.cancel_prompt`, `POST /api/prompts/ID/cancel`): a `queued` prompt is simply cancelled. An SDK
  session's plain prompt that is `injected` and `typed` (delivered, not read) can be taken back: it was sent with
  `uuid` = its id as a UUID, and the runner's `unsend` op asks claude `cancel_async_message` (verified headless 2.1.335:
  `{cancelled: true}` for a message queued mid-turn, which then never runs; a message claude already read, or no such
  message, gets `cancelled: false`, and an unwithdrawn one runs as a turn of its own after the current one). The
  daemon answers 409 "Claude has already read it" for `false` and leaves the prompt as it was. While the runner is
  asked, the prompt id is in `Store.withdrawing` (in memory), so a double tap gets 409 "already being withdrawn"
  without a second ask. On success the prompt is `cancelled` whatever it became meanwhile (`unconfirmed` from the
  reaper, `submitted` from a hook that matched its text: Claude dropped it, so it never read it); if nothing changed the session's state since the delivery (`injecting` still the prompt's), the delivery's
  "working" is replaced by what the runner knows of claude (`session_state_changed`: `idle` → idle, `running` → working,
  anything else → `unknown`: never guessed). Not for commands (`/compact`...: no way to take them back) and not for a TUI
  session (typed into the terminal; nothing to withdraw). The runner is asked outside `Store.lock`. A runner started
  before this existed answers "unknown command": the 409 says to use ⋯ → Update session (runners only pick up new code
  when restarted).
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
* Claude Code's bundled skills (`commands.BUNDLED_SKILLS`: `/code-review`, `/simplify`, `/loop`, `/run`, `/fewer-permission-prompts`; verified to fire `UserPromptSubmit` in 2.1.332, and a name a Claude Code lacks ends `unconfirmed` via the reaper), which aren't on disk
* `/reload-plugins` and `/reload-skills` (`commands.NO_TURN`: synchronous, no hook, verified 2.1.332, so like `/goal clear` the Enter is the receipt)
* installed plugins' skills and commands (`plugins/installed_plugins.json`), as `PLUGIN:NAME`: user/managed installs, plus project/local installs for their own project (and below it); the most specific scope of a plugin wins. A plugin is offered only if `enabledPlugins` says `true` (user, project or local settings, later wins; project settings are read from the install's project and from the session's directory): silence or an unreadable settings file means unknown, so not offered. Managed settings are not read. A plugin from a local `directory` marketplace is read from that directory (as `claude plugin list` reports), not from its possibly stale install cache; `metadata.pluginRoot` is not honoured. Limitation: the list reflects the disk now, but a running Claude only sees plugin changes after `/reload-plugins` or a restart, so a just-installed plugin's command can be refused (the prompt then ends as unknown). Discovery never raises: a malformed plugin file costs only the plugin commands
* `/clear`, `/compact` and `/goal` (the phone-safe built-ins, `commands.PHONE_SAFE`: they're reserved so a skill
  can't shadow them, but unlike menu-openers they produce a conversational effect that works when typed)

Anything else (`/model`, `/config`, `/resume`, …) opens a terminal menu or prints only to the terminal, so it's
refused with a pointer to `grovy attach` (an SDK session has no terminal and takes every command headless claude lists:
see "SDK sessions"). Skill names that would shadow a built-in or alias (compared case-insensitively)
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
`Prompts._no_turn` recognises these (and `/reload-plugins`, `/reload-skills`), so `_paste` treats the Enter it pressed as the receipt — marks the prompt
submitted, returns the session to idle (only if that prompt is still the one being typed, so a dialog or turn that took over isn't overwritten), and delivers whatever was queued behind it.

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

**Claude accounts** (`grovylib/accounts.py`). An account is a Claude configuration directory, `~/.claude-NAME`; `grovy
account NAME` makes it and runs `claude auth login` there. Listed are the ones holding a `.claude.json` or
`.credentials.json` (other tools have a `~/.claude-something` too), never a symlink.
* **The environment.** An account's session gets `CLAUDE_CONFIG_DIR`, and what would override its login is removed
  (`OVERRIDES`: API keys and tokens, `ANTHROPIC_BASE_URL`, the switches to Bedrock, Vertex and the other providers). A
  default session gets no `CLAUDE_CONFIG_DIR`: with it set, even to `~/.claude`, Claude reads
  `$CLAUDE_CONFIG_DIR/.claude.json` instead of `~/.claude.json` (verified, 2.1.357), so it would lose its trusted folders
  and MCP servers and ask its first-run questions.
* **The default, when the user has set the variable.** The daemon's own `CLAUDE_CONFIG_DIR`, else the tmux server's, read as
  it starts (`accounts.adopt_default`): the daemon takes it on, so it checks the folders Claude will use, and writes it to
  `$STATE/claude_home.json` for the CLI. That folder is never "another account", even when it is named `~/.claude-NAME`.
* **A session's home** is the `CLAUDE_CONFIG_DIR` its Claude runs with ("" for none). The registry records `profile`, or else
  `config_dir` (null: none), and `accounts.entry_home` reads it; resume, trust, side questions, slash commands and "already
  open" go by it, whatever the environment of the process asking. An entry from before it was recorded is the default's.
  `grovy new` with `CLAUDE_CONFIG_DIR=~/.claude-NAME` (not the default) records the account.
* **Trust is per account** (`projects.config_file`). New session offers an account the default one's folders as well as its
  own; `create` answers 428 with `code: "untrusted"` and `folder` (what a yes trusts: the whole repository, for a folder in
  one) when the account that will run doesn't trust it. The page asks, and sends the same request with `trust` set to that
  folder, which is recorded in that account's `.claude.json`. Any other `trust` is asked again, and a folder that isn't
  offered is a 400 either way. The sheet is locked while a request runs, and any change in it takes the question away, so
  a yes is always for what is shown. A start that then fails leaves the folder trusted.
* **Resume** of an SDK session checks the trust again and asks in the same way (`grovy resume --trust` in the CLI): the
  account may have been removed and signed in again. Update asks
  the same way, before it stops anything; when the account is gone it is refused.
* **The Worktrees plugin** works in a repository any of the accounts trusts; starting there is still checked as above.
* **Copying a conversation** (`copy_to`, "" for the default account) writes it to the other account under a new id, leaving
  out lines that don't parse (the original may be open). A start that fails removes the copy. Files the transcript only
  points to (subagents' transcripts, saved tool output) aren't copied.
* **Limits.** Issues and new projects use the default account. Rewind and plugins' `start_session(like=)` keep the
  session's account, but not a `CLAUDE_CONFIG_DIR` that isn't an account's.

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
  `~/.claude/projects/`), newest first, by AI title, size and age, in a folded `<details>` below the Start button
  (a long list never pushes Start off screen, and its async arrival moves nothing above it; an answer for a folder
  picked earlier is dropped, and "‹ Back" from a preview returns with the fold as it was). Tapping one shows a preview (first message,
  Claude's last reply), then:
  * **Continue here** starts a grovy session with `claude --resume <id>`.
  * **Fork a copy** adds `--fork-session`, giving a new id and leaving the original untouched.
  * If the conversation is already open in a grovy session, you get **Open session X** instead.
  * If it's open in a plain terminal, only a fork is offered, so there's never a second writer. grovy detects that from
    Claude Code's own `~/.claude/sessions/<pid>.json` (undocumented; best effort, checked against `/proc` start
    times).
* **Session page.** The ⋯ menu is grouped under headers: *Update available* (*Update session*, only when it is out of date), *Conversation* (*Search this conversation*, *Pages* when
  Claude has published any, and extensions such as *Git* and *Document notes*) and *Session* (*Pin session* / *Unpin session*,
  *Rename*, *Stop session*
  — or *Resume session* once it has ended — and *Remove from list* always (on a running session it asks, then
  stops and forgets it: `forget` with `stop: true`, refused for issues before anything is stopped, and the
  *remove* event fires as usual so Worktrees offers its cleanup); ended sessions also get a *Remove* button in the
  list — and *Finish issue* for an issue). Items from `grovy.menu` fall under their `section`, or a trailing *More*
  if they name none, and ends with *Search commands* (the command palette). *Login link* is on the session-list menu
  only. Tapping the title switches between sessions. *Load earlier* pages back through the event log. Yes / No /
  Go ahead chips appear when Claude's last reply ends with a question; they fill the message box. Typing hides
  them but keeps their space until you send, so the conversation doesn't jump.
* **Update session** (⋯ menu, shown only when the session is out of date) restarts Claude with the latest grovy and
  resumes the same conversation. A session is out of date when what it was started with differs from what a start
  now would give: `start_session` records a fingerprint of the `--settings` content plus `SESSION_ENV_VERSION` (bumped
  when the session environment changes) in the registry, and the reconcile loop compares it (`outdated`). An SDK
  session's also covers its runner's code (`claude.RUNNER_MODULES`, hashed from disk): the runner keeps the modules it
  loaded for as long as it runs, so any change to those files, even a comment, makes it out of date. The rest of the
  fingerprint comes from the daemon's own memory, so after new code restart the daemon *before* updating sessions, or
  one may be offered Update twice. The fingerprint is taken before the launch, and a rename carries it over. `outdated` is
  shown as a "!" in a yellow circle on the session's card, on a folded folder that holds one, and as
  a badge on ⋯ when it is open (the menu item has it too). Sessions
  started before the fingerprint existed count as out of date. Hook changes
  apply right away, but the per-session settings file (status line, hook list) is only read when Claude starts.
  It runs only when nothing would be cut off (idle, no background task, no open request, no message being sent).
  Otherwise it says what is going on and offers **Update anyway**, which cuts those off. That consent covers that
  one tap, and the chat records what was cut off.

**Renaming.** Works while Claude runs: the tmux session is renamed live, and the registry keeps the old name as an
*alias*. The running Claude keeps reporting its hook events under the old name until its next start (Claude reads its
settings file only at start), so the daemon routes alias → current name. Old history records are shown under the new name. An
alias can't be taken by another session until the renamed one is removed.

**Forgetting.** A session removed (⋯ → Forget, `grovy forget` noticed by `reconcile`, or a failed start) logs a `Forgot`
record listing the names its records were logged under (its own and its aliases, `SessionLifecycle._tombstone`), so a
later session of one of those names starts with no history: `Store._load` and `history()` drop the records before it that
were logged under a listed name, and only those (a session renamed *to* a forgotten name keeps what it logged under its
own). A session whose registry entry is gone only because it was renamed with no daemon running is not tombstoned
(its alias still leads to it). `reconcile` drops nothing while `sessions.json` is unreadable (`sessions.registry_readable()`: `registry()` then answers `{}`, which is "can't tell", not "all forgotten"). Not cleared, so they show under the name's next session: the prompts and side questions of a removed session, and the pages of one dropped by `grovy forget` (`Store.forget` deletes pages, `reconcile` does not).

**Status info.** Each session's status line runs `grovy statusline NAME`. It forwards model, effort, fast mode and
context use to the daemon (shown by the built-in extension `extensions/context-bar.js` as a full-width bar just above the message box, below
the reply chips, replacing the composer's top line, tap for details; and as "context N%" in the list), then prints your own
configured status line, so the terminal looks the same. The details sheet (and the bar's tooltip) also shows the absolute size, e.g. "243k / 400k": `meta.tokens` is the sum of `context_window.current_usage`'s input and cache tokens, `meta.max` is `context_window_size`; both `null` unless Claude Code reports them as plain finite numbers (a window of 0 or less, a negative or overflowing sum is "not reported"; an SDK runner fills them from `get_context_usage`'s `totalTokens`/`maxTokens`). A hub keeps a peer's two after `peers.rewrite_summary` checks them (like `limits` below). A change of `tokens`/`max` alone updates the meta in memory but is neither saved nor published (they move on almost every API call); the next visible change carries them. The percentage keeps coming from Claude Code, which counts the compaction reserve, so the two need not agree exactly. Your status line is looked up in your user settings and the
session's own project folder, never in the folder Claude happens to be in: a cloned repo's `.claude/settings.json`
must not get its command run without Claude's trust dialog. Sessions started before this existed report it after
their next start. The same payload's `rate_limits` (5-hour and 7-day usage with reset time; account-wide, and only present for
subscription logins after the first reply) is shown in the same details sheet, and by `context-bar.js` as a header button (slot `header`): a disc filled to the fuller of the two
windows (amber past 75%, red past 90%), with "5h 41% · 7d 12%" beside it from 1000px up. Hidden without usage data. The
numbers are the last ones *this session* heard (kept per session in `meta.limits`, and persisted like the rest of `meta`), so an
idle or exited session can be behind the account; the extension therefore never shows a window whose `resets_at` has passed
(unknown, not guessed), and a hub shows a peer's `limits` after `peers.rewrite_summary` re-validates them. Non-finite numbers
(`json.loads` accepts NaN/Infinity) are dropped in `Store.status`, which would otherwise raise in `int()`. The goal banner's right padding on a wide screen is measured, not hard-coded: `fitGoalbar()` (index.html) pads it by what the floating
header cluster covers, re-run on a header mutation or resize. On a phone (≤600px) the
status pill is hidden and the header's slot buttons (usage, PR; the Git chip is laptop-only) are identical icon-only 36px squares
(`.gh-num`, the PR number, is hidden), so the state in words (and the background-run count) is not on the header there; on a laptop the floating top-right cluster gets a fade behind it so conversation text
scrolling under the chips isn't left cluttered (not drawn over the goal banner, which the header would otherwise hide, nor on the home screen).

**Git.** The built-in plugin `plugins/git.py` answers read-only questions about the repository a session runs in,
and does writes only when the user asks: pushing the current branch, and Fetch, Pull and Update main (both below).
The built-in extension `extensions/git.js` uses it:
* ⋯ → Git: a graph of recent commits (Auto by default, all branches, or one). `ref` empty is Auto, `all` is every
  branch, else one full ref name. Auto is the current branch, its remote branches (its upstream and the same name on
  its remote), the local and the remote default branch, and all tags; or everything when on the default branch, when
  origin has no default branch, HEAD has no commit yet, or when git fails while working that out. Auto gives no label to a branch (local or
  remote) whose commit is strictly older than a default branch's tip (it only sits in main's history); tags keep
  theirs, and so do the refs Auto shows (current, its remote, the defaults). A detached HEAD shows HEAD, not the
  branch it came from. It shows the current branch, its upstream (ahead/behind) and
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

The fetch age uses the newest FETCH_HEAD across linked worktrees. Diverged branches offer a rebase prompt.

Unlike the read-only routes, push runs the user's own git config and environment (credential helper, ssh,
`GIT_SSH_COMMAND`/`GIT_ASKPASS`: that is how it authenticates). The repository's own config is another matter: it may
have come with the folder (an archive, a clone's `.git/` a prompt-injected Claude edited). So a push is refused while
the local or worktree config sets anything that would run a program, redirect the push or hand the credential to
someone else (`core.sshCommand`, `askPass`, `gitProxy`, `alternateRefsCommand` (a fetch runs it through a shell for
each repository in `objects/info/alternates`), `credential.*`, `url.*`, `http.*` (a proxy, `sslVerify`,
`curloptResolve`), `protocol.*`, `gpg.*`, `include*`, `push.pushOption`, a remote's `receivepack`/`uploadpack`/`vcs`/
`proxy`/`pushurl`); set those in `~/.gitconfig` instead, which is the user's. That check reads the config with the
push's own command and environment, so it sees what the push will. A remote that is a path on this computer or
`file://` is refused (`local_url()`, and `protocol.file.allow=never` should that miss one): pushing there runs
`git-receive-pack` in that other repository, with its hooks and config. A remote's URL itself can still be changed by
Claude: that is why it is shown and must match. Repository hooks are off (`core.hooksPath=/dev/null`), submodules
aren't pushed along, nothing is signed, `GIT_TERMINAL_PROMPT=0` makes a missing credential fail at once, the push gets
what is left of 25s once the checks ran (under the 30s route deadline), `user:token@` is scrubbed from any URL in an
error (a config key included), and one push runs at a time.

Sync (chips under the graph header, `POST /api/x/git/sync`, ops `fetch`, `prune`, `pull`, `default`). Same machinery
as Push: the user's git config with hooks off (`sync_git()`), `push_safety()`, the local-folder refusal, the 25s
deadline and the one lock. The remote is the branch's own, else `origin`, else the only one; no remote, no chips
(`fetch_from`). Never forced.
* **Fetch, Fetch & prune** run on the tap. `fetch_safety()` refuses a remote whose fetch refspecs write outside
  `refs/remotes/` and `refs/tags/` (`+refs/heads/*:refs/heads/*` would overwrite local branches).
* **Pull** asks first. It needs the session hook-confirmed idle (no background task, queued prompt or pending request)
  and the branch and commit shown, and refuses a repo whose own config has a `filter.*` (checkout runs smudge filters).
  Then fetch and `merge --ff-only`: no merge commit, no rebase. The state is re-checked before the merge, which never
  starts with under `MERGE_MIN` (10s) left, since a kill half-way leaves the files half updated (the fetch is kept).
* **Update main** asks first. It asks the remote for its HEAD (`ls-remote --symref`, leaving `origin/HEAD` alone),
  refuses if the default branch differs from the one shown, then `fetch origin NAME:NAME` without `+`. Git refuses
  a non-fast-forward, or a branch checked out in any worktree (its error is shown); the chip is hidden only when NAME
  is the current branch (use Pull). No GitHub CLI: any host works.
* Pull and Update main pin the URL like Push (`pull_url`, `default_url`, from `fetch_url()`): shown, echoed back,
  refused if Claude changed it meanwhile. Fetch doesn't need it: it only adds remote-tracking refs.

Limitations: the graph keeps a lane's column for its whole length (no compaction); with many lanes they are drawn
closer together, so the graph stays under about 180px. `--topo-order` walks the whole history unless the repo has a
commit-graph file (`git maintenance` and `gc` write one): on a very large repo without one, the graph can hit the 10s
deadline. Hashes in other forms (`abc1234^`, a URL) are not linked. A short hash that is also a branch or tag name
is taken as that ref. Without the plugin (`GROVY_PLUGINS=0`, or a daemon started before it existed) there are no
links, and ⋯ → Git says so (asked again after a minute: plugins load just after the server starts).

**Document notes.** Comments on — and, for LaTeX, edits to — a Markdown or LaTeX file a session works in, for reading
and reviewing a document together with Claude. Markdown (`.md`, `.markdown`) is read-only: the user writes it
themselves and grovy never changes it. LaTeX (`.tex`, `.latex`) is editable in the pane (an Overleaf project is a
folder of `.tex` notes; see "Overleaf"). The built-in plugin `plugins/doc.py` serves the data and the built-in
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
  `claude`. Claude is told this at SessionStart (`WIDGET_GUIDE` in `grovylib/claude.py`): when reviewing, don't edit the
  file; add notes with the command; quote the passage *as it reads* (a `.tex` verbatim, Markdown without its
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

**Overleaf.** Pull and push the git repository a session works in, for syncing an Overleaf project (⋯ → Overleaf).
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
the UI). ⚙ → GitHub pull requests (Alt+G) is the inbox; ⋯ → GitHub lists the session's repository's open PRs, or, in a
review session, opens its PR.

* **Machines.** On a gateway or a mixed trunk the inbox asks `inbox` of every machine that may have the plugin (a
  graft known to lack it is skipped; this computer too on a mixed trunk), in parallel, 15 s each (one machine alone gets
  its route's own deadline), and merges the rows (newest first; repositories counted once). A machine that is offline, lacks the plugin, has no `gh` login or doesn't answer is one warning line
  ("pc: ..."), not a failed inbox. A row remembers its machine, which every later call carries (`{machine}` for routes
  with no session; a session of a graft is `pc:NAME` and goes to pc by itself); rows are named by machine only when more
  than one answered, and a PR on two machines is two rows (drafts and reviews are each machine's own). The plugin answers
  with its machine's own session names (`sessions`, `closed_sessions`, `started`): the page prefixes them (`here()`)
  before opening one or sending it back, never sending a bare name (on a mixed trunk it would act on a same-named local
  session). Rewind does the same for `name`; the graft's session is fetched directly through the proxy, so it needs no
  wait for the list. On one machine nothing changes.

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
  (read-only: no replies or resolving yet); tapping a diff line adds a comment to the draft. A comment may cover several
  lines (`start_line`..`line` on one side of one file: GitHub's `start_line`/`start_side`, which the plugin checks and
  posts): with a mouse, pressing on a line number and dragging to another line of the same side and hunk shades the lines
  and opens the comment box on the last one (a press and release on one line is the ordinary single-line tap); the box's
  *More lines* button does the same by touch (the next tap on the same side of the same hunk widens it, keeping the
  text; a tap anywhere else gives up waiting and opens an ordinary box there; its hint sits in the box, since the banner
  at the top of the pane would scroll the diff away). Switching Unified/Split redraws every file, so it is refused while a
  comment box is open. The range shows as `lines a–b` on the comment, which sits under its last line. `grovy x github comment` still
  takes one line. Your own PR offers
  Comment only (GitHub refuses the rest), and Merge shows only with write access.
* **Editing a draft comment.** Each draft comment (in the review box and under its line) has ✎: the text becomes a box
  in place with Save / Cancel (`POST draft`, `op: "edit"`, by id; the comment keeps its lines, side, commit and author, and
  the draft gets a new version). An edit refused because the comment is gone (sent or removed meanwhile) says so. What is
  typed is kept in the page while a redraw happens (Claude adding a comment), and the box shows in one place at a time.
* **Folded files.** A file the reviewer folds stays folded when the PR is opened again (`localStorage` `grovy-github-folded`:
  `{"repo#N": {path: fingerprint}}`, the 40 most recently used PRs). The fingerprint is a hash of that file's diff lines, so a
  fold holds only while the file is what was folded: a commit that changes it shows it open again (a commit that doesn't
  touch it leaves the fold). Only the reviewer's own toggles are stored (the page's defaults, open when it has comments or
  under 80 lines, are not), and a fold wins over those defaults. Unfolding forgets it. Per browser, not per machine.
* **Send to Claude.** *Send to Claude* in the review box (beside Approve / Comment / Request changes) sends the draft to a
  session instead of GitHub: `POST send` types it to the session the pane was opened from (`ctx.session`; with none, one
  button per review session of the PR, and a note if there are none), by `Api.send`, so the phone's rules apply (queued
  while Claude is busy, never forced). The message starts "About #N:" (the number only: no title or repository, a PR's text is untrusted), then the
  summary exactly as typed, then each line comment as a bullet, `` `path:START-END` (new|old side) `` with its text
  indented under it and no code excerpt. It never says "review" (Claude took the comments for ones already posted on
  GitHub and went looking for them). A line warns when comments were written on an older commit. As with posting, only the version the page
  showed (and the summary on screen) is sent, at once (no confirm: it only types into the user's own session). The comments sent leave the draft, so they can't
  also be posted to GitHub by accident; the summary stays, and a comment added meanwhile stays too. The comments are
  taken out of the draft (a new version) before the message is typed and put back if that fails, so a second send of
  the same version (another tab, a retry) is refused instead of typing the feedback twice; the page then reloads the draft.
  If that session has ended (`exited`), `send` first resumes it (`Api.resume`, as ⋯ → Resume does) and then queues the
  message, which is typed once the restarted Claude is idle; if it can't be resumed the answer is 409 and the comments go back.
  Limitation: `Api.send` answering 200 means the message is *queued*, not typed. If it is then cancelled or fails (the
  session ended, a permission opened while it was typed), the comments are only in that prompt, no longer in the draft.
  The message carries a comment's text whoever wrote it, Claude's review session included (the draft shows who, and the
  user reads it before sending); a comment by a review session that read a hostile PR is therefore the user's own words
  to the session that receives it.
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
  from a daemon still running an older plugin, doesn't mark the plugin missing): its PR is the session badge (below), and
  while Claude is idle (`accepts_input`) Post review / Merge above the message box open the PR pane scrolled to that
  box. They only open the pane: posting and merging still go through its confirms.
* **Merge.** Only the methods the repository allows; the default is the last one used on that repository
  (`prefs.json`). `gh pr merge --match-head-commit <the commit shown>`: if the PR moved, GitHub refuses. The confirm
  dialog warns about failing or running checks, a missing approval, conflicts — it doesn't block: branch
  protection is GitHub's to enforce. *Delete branch* starts at the repository's own setting and only deletes the remote
  branch (gh runs outside any checkout). *Merge when ready* is `--auto`, offered while checks run. After a merge (not
  `--auto`): the user's clone's base branch is fast-forwarded — `git fetch REMOTE base:base` when it isn't checked out
  (git refuses anything but a fast-forward), `git pull --ff-only` in the worktree that has it out only when that tree
  has no uncommitted changes and no session working there is in any state but idle/error/exited (an unknown state
  counts as busy). Anything else leaves it, and says why.
* **Drafts.** A draft PR has no merge box (GitHub refuses to merge one): it has *Ready for review* instead (`POST ready` →
  `gh pr ready`, after a confirm), for someone with write access or its author; GitHub has the last word on access. The
  quick *Merge* of a review session says why when the PR is a draft.
* **Text.** A description or comment is Markdown (`grovy.md`) plus what GitHub's renderer takes and PR bodies lean on:
  `<!-- comments -->` are dropped, task boxes show as ☐/☑, images as `🖼 alt` (a link when linked), and a whitelist of HTML
  becomes Markdown or DOM built with `h()` (`<details>`/`<summary>` as real `details`, nested, closed unless `open`;
  `b i em s code kbd a br p h1-h6 hr li pre`, tables flattened to text). Scripts, styles and iframes are dropped, a
  link must be http(s), unknown tags and `Vec<T>` stay literal text, and code is never touched. Nothing is parsed as HTML.
* **Full screen and its own tab.** The PR header has ⤢ (`grovy.paneFull()`: the pane covers the whole window; Esc leaves
  it before the next Esc closes it, and a redrawn pane stays as it was) and ↗, a link to `#/pr/HOST%2FOWNER%2FNAME/NUMBER[/MACHINE][?session=NAME]`:
  a new tab loads grovy, and the extension's `route` handler opens that PR full screen (`{pane:true, full:true}`; under
  1000px, where a phone's pane is a sheet closed by its backdrop and a full one would have nothing to close it, as an
  ordinary pane). The tab has no session of its own: `?session=` is the one the pane was opened from (a name checked like
  any other, else dropped), where Send to Claude goes (with none, the PR's review sessions only). That pane is *pinned*
  (`{pinned:true}`): no ✕, Esc leaves it be, and ⤢ and ↗ are not drawn, as there is nothing to close, shrink or open again. The hash is checked (a repository shaped
  `host/owner/name`) and anything else is ignored. Both buttons are hidden below 1000px (on a phone the pane is a sheet).
* **A session remembers its PR pane.** The page announces `beforeroute` (the session being left, its sheet still open); the
  extension notes the PR pane if it is still in the page (its root node is connected) with whether it was full screen, and
  opens it again when that session is shown next; a pane closed before leaving is forgotten, and so is the memory once
  used. Only the PR pane, only in this page: a reload forgets, and the git file pane, menus and the inbox are not remembered.
* **Diff view.** The diff is coloured by file name (`grovy.highlight(path, text)`: the git extension's Prism, shared
  through `grovy.highlighter`; none without it, or for an unknown type, a file over 192 KB or a line over 5000 characters). The old
  side (context and removed lines) and the new side (context and added lines) are each tokenised as one text, so a
  string or comment over several lines is right; a file's hunks are joined as if adjacent, so a string left open across
  the gap between two hunks can bleed into the next. A token inside another (an attribute's value in a tag) stays a
  nested span, as in the file pane, so the innermost token's colour wins; one span carrying both classes would take
  whichever rule the stylesheet lists last. Rows are square (`border-radius:0 !important`): a theme's
  universal radius would otherwise cut the red and green bars into pieces.
  The diff's CSS classes are `gh-add` / `gh-del`, never a bare `a` or `d`: core styles `.a` (an assistant message, with
  margins), which put a gap around every added line.
  Highlighting runs on the page's main thread within the size caps (192 KB, 5000-character lines) on files from a PR
  that may be someone else's, unlike the git file pane (the user's own folder): a file crafted to be slow inside the caps
  can stall the tab. Accepted for now; the caps are the mitigation (lower them, or highlight on open only, if it bites).
  *Unified / Split* (a button in the PR header, kept in the browser's `localStorage`, offered from 1000px wide up: a phone
  stays unified) lays a file out as a grid of number, code, number, code: a run of removed lines sits beside the run of
  added lines that follows it, a context line on both sides; the code wraps, so there is no sideways scroll. A line's
  comment spot ("cell") is the same in both layouts, so draft and others' comments show under their line either way.
* **Links.** `#123` in Claude's replies (in a session whose folder is a GitHub clone) becomes a link to that PR, after
  one GraphQL query for the numbers in a message (owner and name passed as variables) says which are PRs. Code spans aren't
  searched, and a number starting with 0 or right after a colour word ("background #333") is taken for a colour code.
  github.com PR links open the PR here (Ctrl/⌘/Shift-click still opens GitHub).
* **Session badge.** `#N` and a glyph for the state of the PR of the session's branch, after the status pill (the
  `header` slot); tapping it opens that PR here (it is a link: Ctrl/⌘/Shift- or middle-click open GitHub in a new tab). `GET current?session=S[&fresh=1]` answers `{pr: {number, title, state,
  url, repo, slug}}` or `{pr: null}`; state is the first of merged, closed, conflicts, failing, draft, open. A review
  session's PR is the one it reviews. Otherwise GitHub is asked for the PRs with head `OWNER:BRANCH` (REST, exact: no
  listing of the repository's PRs) for each owner of the clone's remotes, in the repository gh resolves and, if none, in
  its parent (a clone of a fork; the parent is remembered); an open PR wins, and `gh pr view` gives its state. Kept 60 s
  per repository, branch and set of owners (a merge from the PR screen empties it). The page asks on opening a session, when it goes idle (`fresh`: skips an
  answer over 5 s old), after a merge from the PR screen, when the page comes back in front, and every 120 s while a
  session is open and visible. The route has a slot of its own (`BADGE_MAX`): a poll finding it taken is turned away at once (nothing waits in a daemon route slot) and the page retries once, so polls never take the slots user actions need. At most `OWNERS_MAX` remote owners are asked about: the repository's own, then origin's, then the others by remote name. Tapping the badge sends the session along with the repo, so a peer's session is asked on the peer; the badge call itself bypasses `call()`, so an older plugin's "not found" doesn't mark the plugin missing.
  No gh, login or PR: no badge. A GitHub hiccup is an error answer, ignored by the page (the badge stays, nothing is
  kept). Limitations: a PR whose fork was deleted isn't matched; a branch name reused after its PR was merged shows
  that PR until a new one is opened; a local branch pushed under another name isn't found (only its own name is asked).
* Without gh, or logged out, the routes say so (and how to fix it); without the plugin, ⋯ → GitHub says so.

**Issues.** One small change, in a session and a git worktree of its own, merged back in one tap (`grovylib/issues.py`,
the `Issues` part of `Store`; the page side is the built-in extension `extensions/issues.js`).
* On the home screen an issue's session shows indented (a left-border guide), right below its root project's own
  session, keeping each session's sorted order (`orderSessions` in `index.html`, matching a session's `cwd` against the
  `root` each issue's summary now carries). Several issues of one project stack under it; an issue whose root project
  has no session of its own falls to the end, still indented.
* **Group by folder** (⚙ → *Group sessions by folder*, per device: localStorage `grovy-group-folders`) draws a header
  per `(machine, folder)` above its sessions (`folderGroups`/`sessionNodes` in `index.html`; a lone issue counts under
  its `issue.root`). Blocks from `orderSessions` stay whole and are gathered at their folder's first place, so a pinned
  block lifts its folder (`orderBlocks` is `orderSessions` before its blocks are flattened, so a lone issue's block is
  grouped by its own head). Tapping a header folds it (`grovy-folded:folders`, a list of keys); a folded header shows
  the count and, in a warning badge, how many of its sessions wait for you (a permission request, `needs_input`), so a
  fold never hides one. Alt+↑/↓ (`sideOrder`) steps through the list in the order it is shown. Off by default. "Remove all N ended sessions" counts only the sessions on screen (not those in folded folders). A card drops the folder name under its header, and shows an extension's group name only if it differs from the folder's.
* **Pinning a session** (⋯ → *Pin session*, *Unpin session* once pinned) floats it to the top of the list, marked
  with a small pin glyph (a muted stroked icon, in keeping with the other header icons rather than a colour emoji). A project and its indented issues move as one block keeping their order, so pinning any session in a block
  raises the whole block (pin a nested issue and its project comes up with it). Pins are a per-device view preference,
  kept by name in `localStorage` (`grovy-pins:sessions`); a name no longer in the list is ignored, *Remove from list*
  drops it, and *Rename* carries it to the new name. Nothing server-side changes, so pins differ between devices.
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
  session's Claude reads like any attachment. Pruned by the same attachment TTL. With `?peer=NAME` the upload is streamed to that
  machine (`Peers.upload_target`, same size limits there), so the file is staged where the issue is made; the page reads its
  thumbnail back as `pc:issue-<hex>`.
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
  `<repo>/.claude/worktrees/`; its worktrees simply appear in these lists, marked *issue*).
  * *Trust.* A linked worktree of a trusted repo is trusted without an entry of its own (verified, Claude Code 2.1.332:
    it starts with no dialog and writes none), so `projects.folder_trusted` and `trusted_projects` accept it
    (`_main_repo` reads its `.git` file; `_linked_worktrees` lists them from `<repo>/.git/worktrees/*/gitdir`, so ones
    anywhere on disk are found, a relative backlink resolved against its entry). A `.git` file is believed only if the
    admin directory it names exists and its `gitdir` points back at that very folder (a forged `gitdir:` line in any
    folder would otherwise borrow a trusted repo's name, and Claude would still show its dialog there). `.git` is read
    only if it is a regular file (`_first_line`): a FIFO of that name must not block the daemon. `/api/projects?main=1`,
    which a page asks for when an extension's folder step is registered (for a peer's list too, `peer=NAME&main=1`, unless that peer is known to lack the plugin: the peer applies it to its own repos), leaves out a linked
    worktree whose main checkout is listed too (`projects.main_of_worktree`), so one trusted on its own stays reachable; without it the list is complete. Starting a session in a worktree
    works either way, because the path is checked against `trusted_projects`.
  * *New session.* After a folder is picked, `grovy.newSessionStep` (index.html `folderStep`) lets the extension show a
    step instead: the main checkout (default), each existing worktree (`git worktree list`, so any location), *＋ New
    worktree…* and *Remove a worktree…*. Choosing a place continues into the usual screen for that path (its own
    conversations, Continue/Fork, Start), with the folder list folded behind *Change folder…* (a place was chosen, and the
    list took most of a phone screen; `newSession` folds it when a step's `done` sets `shut`; `back` restores the list). A place with a running grovy session offers *Open session X* and *Start another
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
    The same sheet is offered when a worktree's session is removed from the list: `removeSessions` (index.html) emits
    `grovy.on("remove", sessions)` with the summaries of the sessions that were really forgotten, and the extension
    runs it for the worktree each is in (`cwd`, when `repo.wt`; `remove` accepts any folder inside a worktree and
    resolves its root with `rev-parse --show-toplevel`), one worktree at a time (each sheet waits for its answer; closing
    one by tapping outside drops the rest), skipping issue and main-checkout sessions and ones whose check fails
    (already gone). Stopping a session doesn't offer it.
  * *Session list.* Each session summary carries `repo` (`{root: the main checkout, wt, name}` from `projects.repo_of`,
    cached 5s; peers' copies are validated in `peers.rewrite_summary`). `summary()` runs under the lock and only reads that
    cache (`repo_of(cwd, cached=True)`); `Store._warm_repos` fills it first, outside the lock, so a hung mount can't
    freeze the daemon; on one worker thread waited for at most `WARM_WAIT` (0.5s), so a session on a hung mount
    leaves that thread stuck (no second is started meanwhile) and the list answers with what is cached. The plugin `Api.sessions()`/`session()` warm it before taking the lock and pass `warm=False`. Sessions also carry `start_cwd`, where they were started. `grovy.sessionGroup` (index.html `groupOf`,
    `orderSessions`) lets the extension put a repository's sessions in one block (the first at top level, the rest
    indented, a pin raising the block): a worktree's session is tagged `⎇ NAME` after the repository's name, a main
    checkout `⎇ main` only when the repo has other sessions. Sessions with no `repo` keep the Issues nesting.
  * *Other machines.* The step works for any machine (`ctx.machine`; `grovy.api(..., {machine})` sends the plugin's
    routes with an `X-Grovy-Machine` header, see the plugin-routes paragraph under *Other machines*), so a gateway or trunk can list, create and remove a
    graft's worktrees. Everything stays on the graft: its `plugins/worktrees.py` checks trust, `seen` and running
    sessions against its own disk and sessions (the proxy keeps the two stateless calls, check then confirm, apart).
    The plugin names sessions as the graft knows them (`sessions` in the check): the page shows and stops them as
    `pc:NAME`. "Running here" hints and the offer after a session is removed match the session's machine. A graft that
    lacks the plugin (`grovy.machineHas(m, "worktrees") === false`) gets no step and no `main=1`, so its worktrees
    stay in its project list. The hub's proxy passes an error's message and `code`, not extra fields (`sessions`,
    `risks` on a 409): the page doesn't use them.
  * *Limits.* Removing a worktree is by name from a list; creating and removing aren't in the
    session ⋯ menu. A worktree whose folder was deleted by hand (`git worktree prune` pending) is left out of the lists.
* **Report** (the built-in extension `extensions/report.js`, for bootstrapping grovy on itself) files an issue in
  grovy's *own* repo straight from a picture of the screen. With several machines (a trunk, a gateway) the overlay has a
  machine choice: the report, its screenshot and the issue are made on that machine, in the grovy repo it has trusted
  (not trusted there: that machine answers "trust the grovy repo first…", shown in the overlay). A graft refuses a report
  made from its *own* page (`remote.trunk_host()`, the setup record: its copy isn't the one that gets merged and deployed)
  and says to pick the machine from the trunk's page; the hub sends `routed: true` with a report it proxies, which skips only
  that refusal (the user chose the machine). `Alt+R`, or a two-finger press-and-hold anywhere (~0.55s; a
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
  session: `fresh`, in memory). Answering (a terminal session; an SDK one, the default, has no dialog: see "Trust" under SDK sessions): the session is started as any other, then `newproject.accept_trust`
  reads the visible screen (`capture-pane` without scrollback; the only other screen reading grovy does is the plan
  dialog's, see "Plan mode") and presses Down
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
(`h(..., {ctx: el => [...]})`; extensions: `grovy.contextMenu(node, items, {append})`: `append` adds to the node's own items instead of replacing them); the menu lists the nearest one's, then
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
(`= -2`); plain `(`, `|` get no spacing, as in TeX. Claude is told about the delimiters in `WIDGET_GUIDE`. Not done:
macros (`\newcommand`), `\tag` numbering, line breaking of long inline math, display math inside list items, and
a `|` inside math in a table row (it splits the cell: Claude can write `\vert`). False positives remain possible
for `\(…\)`/`\[…\]` in prose about regexes.

**Widgets.** Claude's reply can contain ` ```widget ` blocks holding one JSON object: `chart` (bar, line, pie),
`stats`, `progress`, `note`, `log`, `checklist`, `choices`, `form`, `diagram` or `image`. The page draws them itself with DOM and SVG
(the renderers are the built-in extension `extensions/widgets.js`, one `grovy.widget` per type: `custom.js` can replace one,
or turn them all off with `grovy.disable("widgets")`, after which every block shows as not shown);
nothing from Claude is run or parsed as HTML. Invalid JSON or an unknown type shows "Widget not shown: <reason>"
followed by the raw block. `choices` and `form` only fill your message box (asking first if it already holds a draft);
you send it like any message. Claude learns the format from grovy's `SessionStart` hook (`additionalContext`, the
`WIDGET_GUIDE` text in `grovylib/claude.py`), on every start, resume, `/clear` and `/compact`. Hooks run the code
as it is on disk, so a changed guide applies without a restart. `GROVY_WIDGETS=0` turns the guide off. The terminal shows the raw JSON,
so Claude is told to keep the key facts in plain text too.

**Image widget.** `grovy image FILE [--caption T]` checks the file is a real png/jpg/gif/webp (extension and magic
bytes, ≤ 20 MB), copies it to `STATE/images/SESSION/DATE-TIME-RAND-NAME` (mode 600, kept like pages, never pruned)
and prints a ` ```widget ` block `{"type":"image","src":"SESSION/FILE"}` for Claude to put in its reply. The page
fetches it from `GET /api/images/SESSION/FILE` (logged in; name pattern and image types only; `O_NOFOLLOW`; served
as an image with `default-src 'none'`), so a widget can only show images grovy copied, never an arbitrary path.

**File sharing.** The built-in plugin `plugins/share.py` lets a session's Claude hand the user *any* file to download
on the phone: `grovy x share FILE [--caption T]` (the CLI `x` verb forwards to the plugin's `command`, see
"Plugins"). Unlike the image widget, the file is **not** copied — `grovy.download(path)` registers the file's path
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

**Sending only what changed.** A session's answer is often 200-470 KB and is fetched again on every live event, so the
page asks `GET /api/sessions/NAME?have=TAG`, TAG naming the answer it holds (empty: none yet). `grovylib/delta.py`
fingerprints each event and prompt (ids alone don't do: live cards and prompts change in place, old steps are trimmed)
and answers with the changed ones in `events`/`prompts`, all their ids in order in `delta`, and the new `tag`;
everything else is always sent whole. The fingerprints of the last 64 answers are kept in memory: after a daemon
restart, or for a tag it no longer knows, the answer is whole. Without `have` the answer is as it always was. The page
merges into the answer it held when it asked (`fetchDetail`), and asks for everything if a part is missing, then no
longer sends a tag for that session until the event stream reconnects (a hub still running older code forwards `have`
to a newer peer and mixes up the prompt ids; without this each refresh would fetch twice until it restarts). Answers of
over 2000 items (only a misbehaving peer's) are always whole, so they can't fill the memory. For another
machine's session the hub does this itself, after its rewrite: `have` isn't forwarded and a peer's `tag`/`delta` are
dropped, so the phone's link is spared, not the one between the machines.

**Live widgets (from scripts).** A long command Claude runs (training, a build, a batch job) can show cards in the
chat *while it runs*, between your message and Claude's reply, and update them in place. Sessions get grovy's folder
appended to `PYTHONPATH` (after any entries of your own), so a script can `import grovy`:
`grovy.track(iterable, title)` (a progress bar, like tqdm), `grovy.progress(title, total)` with `.set(n, note=)` /
`.advance()`, `grovy.note(markdown)`, `grovy.log(title)` (a file-like object showing the last lines written, ANSI
colours stripped) and `grovy.show(widget)` → `.update(widget)` for any widget type. Shell equivalents:
`cmd | grovy tail --title T` (copies stdin to stdout unchanged), `grovy progress KEY N --max M [--done|--failed MSG]`,
`grovy note TEXT`, `grovy show JSON --key K`. The guide tells Claude about them, for scripts it writes to run, not
for your code. Sessions started earlier get the path spelled out in the guide until their next start.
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
config with `claude --settings $STATE/hooks/NAME.json auto-mode config`. The guide also tells Claude to run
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

## SDK sessions

A second session backend next to Claude Code's terminal UI (the registry entry's `kind`: `"sdk"`, or `"tui"`, which is also
what a missing key means). An SDK session is web-UI only: claude runs headless, there is nothing to attach to and no live
token streaming (the phone shows the same events as for a TUI session). It uses the same Claude login and settings.

**Process.** It is still a tmux session `grovy-NAME` with the same tags and environment, so liveness, reconcile, kill,
rename, the OOM guard (it moves the runner and its child claude) and `import grovy` in scripts work unchanged. The pane runs
`grovy sdk-run NAME -- ARGS` (`grovylib/sdkrun.py`) instead of claude; `sessions.start_session(..., kind="sdk")` picks that
argv, and `SessionLifecycle.create(..., kind=)` takes the kind (default `"sdk"`: see "Choosing the backend" below). The runner spawns
`claude -p --input-format stream-json --output-format stream-json --verbose --permission-prompt-tool stdio` with the
session's own flags (`--resume`, `--fork-session`, `--model`, `--permission-mode`; the ⚙ → Model default as for the TUI),
`--session-id UUID` for a new conversation or a fork (so the id is known at once; verified that claude accepts it with
`--resume --fork-session`; never with `--continue`/`-c`/`-r`/`--resume ID`/`--resume=ID` alone, which claude refuses: `claude.split_resume`
recognises every form, and the registry forgets them all so `grovy resume` adds its own `--resume ID`; after `--continue` the id is learned from the stream), and `--settings` of a file with the auto-mode hints and the attachments folder but no hooks and
no status line (`claude.sdk_settings`). Claude's own system prompt is kept; grovy's context (widget guide, the user's
`instructions.md`: `claude.session_context(name, issue=False)`, the same text the SessionStart hook gives a TUI session) goes in
`--append-system-prompt`. An issue's note is **not** there: it can quote text a stranger wrote (a pull request's title), which
must not become system-prompt text. It goes in as `additionalContext` of the first main-agent UserPromptSubmit callback after each
SessionStart (start, `/clear`, `/compact`; `Runner.run_hook`), where a TUI session gets it as SessionStart context. When claude exits the runner exits, and reconcile marks the session exited. SIGHUP/SIGTERM
(tmux kill) terminate claude. claude's stderr goes to the pane.

**Hooks.** `initialize` registers a callback for every event in `claude.HOOK_EVENTS` but PermissionRequest. Each
`hook_callback` is handed, in order, to `hook.handle(name, payload)`, the function `grovy hook` (`cmd_hook`) also calls; the
dict it returns is the control response (PostToolUse steering is `additionalContext`, exactly as for the TUI). Verified
(claude 2.1.335): claude does not send SessionStart for startup or `--resume` to callbacks (it does for `/clear`, `/compact`),
so the runner synthesizes it right after `initialize` (`source` startup/resume, the session id, the transcript path Claude
files it under); it is the same record as in the TUI. A `/clear` changes the session id; `handle` keeps the registry's
`claude_session_id` current, as for the TUI. `can_use_tool` requests (what would be a terminal dialog) are turned into a
PermissionRequest payload and go through the same `handle`, in a worker thread each; allow answers `updatedInput` (the
original input, or the answers to an AskUserQuestion), anything else (a deny, a request that ended with no decision) is a
deny: never an allow. A permission request is sent only once the outbox is empty, so an older event can't land after it
and undo `needs_input`.

**SDK permission cards.** Claude waits without a timeout for a `can_use_tool` answer (verified: 260 s), and there is no
terminal to fall back to, so the daemon gives an SDK session's request no expiry (`expires` is null, the card has
`sdk: true`) and no `PERM_TIMEOUT` park/terminal fallback (`wait_permission`, `decide` and `choose_plan` skip the
expiry checks): it stays until the user answers, interrupts, or the session ends, and nothing is ever auto-approved or
auto-declined. The card says why claude asks: `perms._why` turns the request's `decision_reason` (text, or an object with a
`reason`) and `blocked_path` into `why` (each part clipped on its own, so a long reason can't push the path out), shown as a
"Why:" line on the generic Allow/Deny card, through `vis()` like the rest of it (the path comes from the tool's input);
nothing when claude gave neither. TUI cards have none (the terminal dialog says it), nor do question cards or a plan card
an extension draws. The runner's own wait has no timeout either (`ask_permission` ignores the hook's). TUI behaviour is unchanged.
What ends a card early, each with a note that does not say "terminal": claude withdraws it (`control_cancel_request`: the
runner closes the daemon's connection, the card expires; the session is then `working` until the turn's result frame ends
it, never `unknown`, because claude is no longer blocked and the result frame is coming); the turn ends
(`Store.turn_ended`); the session ends. After a daemon restart the runner asks again, so the card comes back once (the
daemon's requests are in memory only); a new request with the `tool_use_id` of a pending one replaces it ("asked again"),
so a reconnect can't leave two cards. A decision already delivered is not asked again (the runner answers claude once,
then forgets the request). A decision lost with the daemon (written, never received) is asked again: the user decides
twice, never zero times with an effect.
*Interrupt.* `Store.interrupt` of an SDK session is allowed with a card open (the TUI refuses: there it is answered in the
UI). It sends claude the interrupt with `spare_background_tasks: true` (as the TUI's Esc, it ends the turn only: verified on claude 2.1.335 with a
background Agent running `sleep`, a bare interrupt kills the background agents and their commands (`task_updated` status `killed`), with the flag they carry on); claude cancels the request itself, and the card is expired too (only the main agent's:
a background agent's card, `agent_id` set, stays, as it does at the end of a turn). The ■ button shows while a card is open,
but the session is set `working` ("interrupting") only if a main turn was running when it was tapped (working, or a main-agent
card open) and nothing changed while the runner answered (the turn didn't end, no queued prompt started); with only a background
agent's card open nothing would ever end "interrupting". The tool is denied by claude's own interrupt (no answer is sent to a withdrawn request).
*Too large to show.* A request over `MAX_REVIEW` still can't be approved, as in the TUI, but for an SDK session the card
says so and offers only Deny (the TUI card points at the terminal); Claude is told the denial and can do it in smaller steps.
*Questions.* AskUserQuestion is the existing question card; its answers go back as `updatedInput` (the original `questions`
plus `answers` keyed by question text), free text included (verified in a real run).
*Plans.* ExitPlanMode is answered through the permission response, not by pressing a number in a dialog:
`Store.choose_plan` (what the plan-mode extension calls, unchanged) replies `allow` with
`updatedPermissions: [{"type":"setMode","mode":M,"destination":"session"}]`, M = `perms.SDK_PLAN_MODES`: "auto" (the
option "use auto mode") is mode `auto`, "manual" ("manually approve edits") is `default`. Without `setMode` claude drops
to `default`. A plain allow of a plan is refused (400); a reject with feedback is a deny carrying the words, Claude revises
and asks again. The reply reaches the hook output as `updatedPermissions` (`hook.permission_output`, only ever set for SDK).
*Suggestions.* The card has no "always allow" options in the TUI either, so `permission_suggestions` are passed in the
request payload but not shown or applied.

**Outbox.** Everything the runner tells the daemon (hook records, status line, turn ends) goes through one ordered queue
that retries until the daemon answers (it is away for about a second when restarted); each message carries `"ack": true` and
the next is sent once the daemon has applied the last, because every connection is its own thread there and back-to-back
sends could be applied out of order. Only `{"ok": true}` counts as applied: a closed connection with no answer (the daemon died
or failed on it) is sent again, and the daemon acks even a message it refuses as invalid; one that is never acked is dropped
(logged) after `MAX_FAILS` answers, so it can't block the rest (a daemon that is simply down is waited for without limit).
The turn-end message goes through the same queue as the hook callbacks (`hookq`), behind those queued before the result frame,
so a late PostToolUse can't set a finished turn `working` again; a callback claude has cancelled is not run. A PostToolUse waits up to 3 s for its steering answer, then goes on without (and without
asking for steering, so nothing is taken from the queue for nobody). A permission request that loses its connection to a
restarting daemon simply asks again. Messages queued while the daemon is down are applied when it is back.

**Daemon to runner.** The runner listens on `<state>/sdk/NAME.sock` (`core.sdk_sock_path`, with the same long-path fallback to
`$XDG_RUNTIME_DIR` as the daemon's own socket, decided by the longest possible name so a rename never changes the folder: `os.rename`
can't cross filesystems; renamed with the session) for one JSON line: `{"op":"prompt","text"}` (a user
message, written whole: no chunked typing and no 20,000-character limit), `{"op":"interrupt"}`, and
`{"op":"control","request":{"subtype":...}}` for any control request (answered `{"ok":true,"response":...}`). `Store.paste` and
`Store.key` default to a dispatch on the session's `kind`: the TUI as before, or `sdkrun.command` (Escape is an interrupt, any
other key an error). `Store._paste` does not take a command like /reload-plugins as "done at Enter" for an SDK session: its
result frame ends it.

**Ending a turn without a hook.** An interrupt (Esc) fires no hook in the TUI, so there the session is left `unknown`. Here the
result frame is a confirmation: when a `result` arrives that no Stop/StopFailure hook (or `/clear`, and `/compact` typed by
us, whose SessionStart is their end) preceded in this turn, the runner sends `{"type":"turn_ended", reason: interrupted |
command | ended, result, ...}` and `Store.turn_ended` sets a *working* session idle (and confirms an injected prompt: a built-in
command like `/context` fires no UserPromptSubmit; its answer is `result`, kept for later use). It sends nothing when a Stop
came first (unless the turn was interrupted after it: a Stop hook of the user's had sent Claude on working), and nothing when
a prompt was written that Claude hasn't taken up yet (no `system/init`, UserPromptSubmit or `running` since: the result
belongs to the turn before), so a late result can never turn a new turn idle. Needs
`CLAUDE_CODE_SDK_READS_SESSION_STATE=1` (set by the runner) for the `running` frames; without them
`system/init` and UserPromptSubmit still say it.
*With background agents* (verified 2.1.346, 2.1.354) claude stays `running` while an agent lives and doesn't say it again per
turn. So the "a Stop came" flag is set as the Stop frame is read (claude doesn't wait for StopFailure's answer, its result can
overtake it) and cleared by the result, and `system/init` (sent for each turn, local commands included, but not for a prompt
merged mid-turn, and only at the end of `/compact`) also says that a prompt was taken up. Otherwise one Stop would hide the
end of every later turn that has none (`/context`, an interrupt, the case below), leaving the session `working` for good.
*Usage limit.* A background agent that hits the limit fails, and its notification starts a turn, which fails too
(`StopFailure`, `error: rate_limit`: the session shows the error). For the agents that fail after it, claude may only file the
notification: UserPromptSubmit, then an empty result with `num_turns` 0, no model call and no Stop. `Store.turn_ended` then
shows again how the last turn ended (`s["settled"]`: `error`, "failed: rate_limit"), since nothing new happened (the unread
plugin still marks it). Such a result carries `origin.kind` `task-notification`, which the runner forwards: it is never the
receipt of a prompt, and if one was handed over meanwhile the session stays `working`, as claude reads that prompt next. A
command handed over just as a notification's turn ends with a Stop finds the session `idle`: its result still counts.
A terminal session gets no result frame, so there a filed notification can leave it `working` until Claude's `idle_prompt`
notification, if one comes.

**Status line.** Claude runs no status line headless. The runner sends the daemon the `statusline` message `grovy statusline`
sends (`hook.STATUS_FIELDS`): the model (the resolved id from `system/init`, shown by its display name from the `initialize`
answer), the effort from the hook payloads, `rate_limit_event` windows (a 0-1 fraction there, percent here), and after each
result the context percentage of `get_context_usage` (`mode: "summary"`, no model call).

**Commands.** An SDK session may be sent every command headless claude lists (`initialize`'s `commands`: built-ins, skills,
plugins' commands, kept by the runner and refreshed by `system/commands_changed`; the daemon asks it with the socket op
`{"op":"info"}`, every time: it answers from memory, and a daemon restart loses nothing). `GET /api/sessions/NAME/commands` and `prompts.enqueue` use
that list, not the TUI's `PHONE_SAFE`; the TUI's rules are unchanged. If the runner doesn't answer, a slash command is
refused with 409 (its commands aren't known). Not sent, with a message naming the grovy way (`commands.SDK_REFUSED`): what
claude has no headless equivalent of or grovy does itself (`/resume` and `/continue` -> Continue a conversation, `/rewind`
and `/fork` -> Rewind, `/exit` -> Kill, `/export` -> Share, `/permissions` `/hooks` `/memory` `/add-dir` -> edit the settings
or CLAUDE.md files, `/plugin`, `/login`, `/logout` -> a terminal, ...). A name claude doesn't list is refused too: an
unknown `/x` would reach the model as plain text. `/rename` is refused (it would rename only claude's conversation title,
not grovy's session): use Rename. `/btw` stays what the page does itself (a side question) for both kinds.
*Output.* Local built-ins (`/context`, `/usage`, `/model X`, `/effort X`, `/recap`, `/mcp`, `/output-style` ... verified: they
fire no hook, `num_turns` 0) answer in the result frame; the runner's `turn_ended` (reason `command`) carries the text and
`Store.turn_ended` records a **`CommandResult`** event `{prompt, text, error}` (nothing for an empty answer, as `/clear` and
`/compact` give), marks the prompt submitted and sets the session idle, so the queue goes on. The page draws it as a reply
(markdown, folded when long) under the command's name. Plugins see it in `on("event")` and extensions in `render`; a reply to
read or forward is still only `Stop`. `/effort X` fires no hook, so the runner takes the new level from its answer
(`Set effort level to X`) for the status line.

**Settings from the phone.** `GET/POST /api/sessions/NAME/settings` (`grovylib/sdkset.py`; 409 for a terminal session or an
exited one; proxied to peers; the machine's `/api/info` says `features: ["sdk-settings", "sdk-sessions"]`, which the page checks for `pc:NAME`
sessions). GET gives what the pickers show, from claude's own `initialize` answer: the models (value, name, description; not
the `default` entry: `set_model` with null resets to the *account* default, not the launch model, so there is no "reset"),
the efforts the current model supports, the permission modes, and the current values. POST takes exactly one of `model`,
`effort`, `mode` and sends the runner a control request: `set_model` (takes effect with the next message), `apply_flag_settings
{"settings":{"effortLevel":L}}`, `set_permission_mode`. Claude validates only the mode (an invalid effort is answered
success and ignored), so values are checked against the lists first (400). Modes offered: default, acceptEdits, plan, and
auto when the model supports it; not dontAsk or bypassPermissions (nothing is approved unasked). The runner applies the
answer to its status line at once and records a `Settings` event (`{model|effort|mode}`, a line in the conversation).
*Mode.* The runner follows the permission mode from `initialize`, `system/init`, `system/status`, `set_permission_mode` answers
and a plan approved with `setMode`, and sends it with the status line (`permission_mode`, only for an SDK session's `meta.mode`).
The model is known from `initialize` + the launch `--model` before the first message (claude's `system/init` comes with it).
The page: the context-bar sheet lists the mode, and the built-in extension `extensions/sdk-settings.js` adds ⋯ -> Model and
permissions and a quiet line above the message box with the mode, model and effort (`st.meta`, from the status line).
The models offered are the ones claude listed at `initialize`, after any of `claude.MODELS` it didn't list (by full id): a
Claude Code older than a model takes its id without listing it. The account may still lack such a model; then the next turn fails.
*Fast mode.* Shown, not switchable: `fast_mode_state`/`fast_mode_disabled_reason` come back as `off`/`sdk_opt_in_required` and
claude answers `/fast on` with "Fast mode is not available in the Agent SDK". `apply_flag_settings {"fastMode":true}` clears the
opt-in reason, but on the account tested the reason then becomes `preference` and fast mode stays off, so a working toggle
could not be verified: POST `fast` is refused (409) and the sheet shows it disabled.

**No terminal.** `grovy attach NAME` and `grovy logs NAME` say the session has no terminal; `GET /api/sessions/NAME/screen` and
`POST /api/sessions/NAME/terminal` answer 409 (so `grovy attach pc:NAME` and `grovy logs pc:NAME`, which call them, print that
message). The page's hints for a session that needs input, is starting or fails to deliver never send an SDK session to
the terminal; `grovy attach` text stays for terminal sessions.

**Differences from Terminal sessions.** The one list (the user-facing version is in `docs/guide.md`). *Inherent* = headless
claude (2.1.335) does it that way; *grovy* = our choice, could be improved later. What is the same: hooks, permission cards, plans,
questions, steering, subagents, background tasks, the steps view and Rewind work from the same payloads and transcript.

| difference | |
|---|---|
| No terminal: `grovy attach`, `grovy logs`, the screen and `POST .../terminal` say so (409); the page never points an SDK session at a terminal | inherent |
| No live token streaming: the reply appears whole, when the message is complete. Claude can send partial chunks (`--include-partial-messages`, `stream_event` frames); the runner doesn't ask for them and the page has no unfinished-message view | grovy |
| Fast mode can't be verified headless: the state is shown, the toggle is disabled, `POST fast` is 409 (see "Fast mode" above) | inherent |
| `/model X` and the model picker apply from the next message | inherent |
| The effort is unknown until set or the first hook payload (the TUI's status line reports it from the start) | inherent |
| Terminal-only commands are refused with a pointer to the grovy way (`commands.SDK_REFUSED`: `/resume` `/continue` `/rewind` `/fork` `/exit` `/quit` `/export` `/rename` `/permissions` `/allowed-tools` `/approved-tools` `/hooks` `/memory` `/add-dir` `/plugin` `/plugins` `/login` `/logout` `/status` `/cost` `/theme` `/vim` `/statusline` `/terminal-setup` `/ide` `/keybindings`); any name claude doesn't list is refused as unknown (an unknown `/x` would reach the model as text); `/focus` and `/color` are terminal-only in claude's own list, and what it answers is shown as the reply | inherent (the list) / grovy (the pointers) |
| `/rename` is refused: it would rename only claude's conversation title; use Rename | grovy |
| `/mcp` prints only a count of servers, `/agents` (the wizard) doesn't exist | inherent |
| `/doctor`, `/init`, `/import` are skills that run a model turn (and may ask permissions) | inherent |
| A user skill named like a refused built-in is not offered or sent: the filter is by name | grovy |
| The startup/resume SessionStart hook isn't delivered over the stream: grovy synthesizes it (`/clear` and `/compact` are delivered); hooks in the user's settings.json, including their SessionStart, still run | inherent / grovy (the synthesis) |
| No SessionStart context after `/clear` (the system prompt keeps it; adding it again would duplicate it) | grovy |
| An edit of `instructions.md` reaches a running session only on Update (the context is in `--append-system-prompt` at start; the SDK fingerprint includes the guide and the instructions, so Update is offered) | inherent |
| An issue's note reaches an SDK session as context of its first prompt (after each start, `/clear`, `/compact`), not in the system prompt: it can quote a stranger's text | grovy |
| The workspace-trust dialog is skipped, and the folder's hooks, MCP servers and settings run at once: grovy enforces trust itself (see "Trust") | inherent / grovy (enforcement) |
| The trust write to `~/.claude.json` isn't locked against a concurrent writer (a write of Claude's in that instant could be lost; trust is only added) | grovy |
| A request over `MAX_REVIEW` can only be denied (the card offers only Deny; the TUI card points at the terminal) | grovy, same as the TUI |
| No "always allow" suggestions on the card (`permission_suggestions` are passed on, not shown); the TUI card has none either | grovy, same as the TUI |
| Permission cards never expire, and no request is auto-answered: nothing to fall back to | grovy |
| An Allow tapped in the instant claude withdraws the request (`control_cancel_request`) can show as allowed though claude never received it; the card ends `failed` and the session is `working` until the result frame ends the turn (not `unknown`) | inherent (race) |
| An SDK built-in command may run longer than `CONFIRM_TIMEOUT` with no UserPromptSubmit: the reconcile reaper gives an SDK session's in-flight prompt `states.COMMAND_TIMEOUT` (600 s) while its tmux session lives (the result frame is the receipt: `Store.turn_ended`), where a Terminal session's becomes `unconfirmed` after 30 s. A lost `turn_ended` can therefore block the queue for at most that long | grovy |
| A lone surrogate in claude's tool input or output can't be written as UTF-8: the event log and state file escape it (`core.json_text`), and the runner writes ASCII JSON to claude (a plain `ensure_ascii=False` dropped permission answers silently) | grovy |
| Queued messages are never typed (steering is how a message reaches a working session), as for the TUI | grovy |
| Rate limits come only from `rate_limit_event` (`unifiedWindows`: five-hour and weekly, sent at the start of a turn), so they appear after the first reply and are as fresh as the last turn; `get_usage` isn't used | grovy |
| The context percentage is `get_context_usage` (summary) after each result, so it's absent until the first reply | inherent |
| `grovy ls` shows no backend (trunks parse its columns); the session list marks a terminal session with " · terminal" | grovy |
| `grovy new pc:X` doesn't check that the peer has SDK sessions: an older peer starts a terminal session (the page checks `features`) | grovy |
| `grovy new --trust` is refused for a peer | grovy |
| `grovy new` records the trust before the runner starts (claude rewrites `~/.claude.json` at start-up); a start that is then refused leaves the folder trusted: you said so with `--trust` or yes | grovy |
| Each runner message carries a `mid`; the daemon applies a `mid` once (the last 4096; `SEEN_MIDS` in `grovyd.py`), so a resend after a slow ack is dropped. A daemon restart forgets them: a message applied just before it, whose ack was lost, applies again. A duplicate arriving while the first is still being applied waits for it (up to `DUP_WAIT`, then is not answered and the runner resends) before it is acked, so a later message can't overtake it | grovy |
| Steering a PostToolUse answer that reached nobody (the runner's 3 s wait ended, or the connection broke) goes back to the queue (`Store.untake_steers`), to be steered at the next tool call or typed-in as a prompt at the turn's end | grovy |

**Choosing the backend.** The field is `kind`: `"sdk"` or `"tui"` (the registry's and the summary's own name for it).
Every way of starting a session gives SDK unless told `tui`:
* `POST /api/sessions` `{kind}`: missing or null is `sdk`, anything but the two strings is 400 (`Store.create`). The
  new-session sheet has a "Runs as" choice (SDK / Terminal), SDK first; it is remembered only within the sheet (going back
  from a conversation's preview, switching machine), a fresh sheet starts on SDK. It is offered, and `kind` sent, only for a
  machine that says `"sdk-sessions"` in its `/api/info` `features` (this one always): an older peer would ignore the field and
  start a terminal session, so for it the choice is hidden and nothing is sent (it starts what it always did). The same
  daemon's `/api/projects`, `/api/issues` and `/api/projects/start` have no field: SDK.
* `grovy new [--tui|--sdk] [--trust] NAME PATH`: SDK by default. The flags may follow NAME PATH (before any `--`; they are
  taken out of the claude arguments, `remote.take_new_flags`). `grovy new --tui pc:NAME` / `trunk:NAME` forward the choice
  (`--sdk`/`--tui` are sent as `kind`; without either the machine's own default applies). `grovy ls` shows no backend
  column (its plain columns are parsed by trunks); the session list shows ` · terminal` on a terminal session.
* Issues (`create_issue(kind=)`, and so the github plugin's review sessions via `Api.start_issue(kind="sdk")`), New project
  (`start_project(kind=)`) and `Api.start_session(kind=None)`: SDK. `start_session(like=X)` with no `kind` takes X's backend, so
  Rewind's copy of a conversation runs as the session it was made from. Resume, Update (`Store.restart`) and
  `grovy resume` restart with the registry's own `kind`; nothing switches a session's backend.
* `peers.rewrite_summary` keeps `kind` and reduces it to `"sdk"`/`"tui"` (an older peer sends none: `tui`, which is what it
  runs). `POST /api/sessions` to a peer forwards the body, `kind` included.

**Trust.** A TUI session in a folder Claude hasn't been told to trust stops at the workspace-trust dialog and its hooks wait.
Headless claude has no dialog and runs the folder's hooks, MCP servers and settings at once, so for an SDK session grovy
asks for the consent itself, only ever at the moment it is given (nothing is remembered but the trust Claude itself records):
* The new-session sheet, `create` and `create_issue` only ever start in a folder `projects.trusted_projects()` lists (the
  same rule as for the terminal: a git repo is its own boundary; an issue's worktree is a linked worktree of a trusted repo),
  so the folder list *is* the consent, for either backend.
* `grovy new` of an SDK session in a folder that isn't trusted (`projects.folder_trusted`) refuses unless `--trust` is given
  or, on a terminal, the user answers yes to "Trust it and start?" (default no); without a terminal and without `--trust` it
  refuses and names `--trust` and `--tui`. Then `projects.trust_folder` writes `hasTrustDialogAccepted` for the folder (its
  git root) into `~/.claude.json`, as accepting the dialog does: it replaces the file atomically with every other key
  untouched, never touches one it can't read, and isn't locked against Claude writing the file in the same instant (a write
  of Claude's in that moment could be lost; trust is only added). `--trust` is refused for a peer (a folder is trusted there or
  not). `--tui` keeps the old behaviour (the dialog, and the note about it).
* New project: the consent is the existing one (the first session of a blank project, or a clone's "Trust" after its list of what
  it would run). `Lifecycle.trust_folder` records the trust *before* the runner starts (claude rewrites `~/.claude.json` at start-up and would race
  it; no dialog to press keys in: `accept_trust` is for `kind="tui"` only); a failure to write it starts nothing (409) and the
  project stays to try again. `grovy new` records it before the runner starts too (a start refused after that leaves the folder trusted).

## Unread

A blue dot on sessions with news you haven't looked at, in the session list only (home screen, wide-screen sidebar). An
overlay, never a state: `states.py`, the typing gate and the list order don't know about it. `plugins/unread.py` keeps
the marks (`$STATE/plugins/unread/unread.json`, `{session: when}`); `extensions/unread.js` draws them (on by default).

* **News:** `grovy.on("state")` going to `needs_input`, `error` or `exited`, or `working`→`idle`. Nothing is marked
  while the extension is off; a first run or a damaged file starts with no marks.
* **Read:** a visible page with the unread session open says `POST seen {name, upto}`, once per mark (a call that failed is tried again at the next look). The plugin drops
  the mark only if it is not newer than `upto`, then `publish()`es so every device redraws. The field is `name`, not
  `session`: a `pc:NAME` there would route the call to that machine.
* **Other machines:** the hub holds every mark; peers need nothing. `Peer._refresh` diffs each fresh list against the
  last and calls `Peers.state_changed`, so changes during a link outage arrive with the first list after it (a pending
  permission counts as `needs_input`). A user plugin's `on("state")` thus sees `pc:NAME` sessions too. A gateway loads
  `unread` beside `push`.
* **Idle stops** are not news: the Idle sweep's `exited` and its "Idle stop" record, in either order, leave no mark (one
  you already had stays). A stop from the CLI or the page still marks.
* **Traffic:** the page looks at most once per 2 s; `redraw()` draws the list only. `Api.publish()` does nothing on a
  headless graft (its trunk would resync everything for a nameless message).
* **Limits:** two changes between two peer refreshes show as one. A hidden page never reads. Removing a session from the
  page clears its mark (`on("remove")`); one removed or renamed otherwise (`grovy forget`) keeps its mark
  until it is dropped, after 30 days or past 500. A state a peer reports that this grovy doesn't know arrives as `unknown`.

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
fresh before the refresh starts, so a burst of tabs starts one). `logs` reads `GET /api/sessions/NAME/screen?lines=N` (X-Grovy).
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
environment (setup asks a graft, default no, and writes it into the unit): it is a full terminal (tmux runs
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
  a peer keeps working when the link is down (sessions, hooks and permissions in the terminal; it has no phone page,
  see "Headless graft"). Nothing peer-specific runs on the peer except the tunnel and `?notify=1` below.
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
* **What is proxied** (`Peers.handle_get` / `handle_post`, called first in `do_GET` / `_route_post` only when peers
  exist): a session's detail, history, pages and commands; prompts, interrupt, rename (within its machine), restart,
  resume, kill, forget; permission and question answers; prompt cancel; page view/share/delete and shared pages;
  attachment and image thumbnails (only `image/png|jpeg|gif|webp`, re-served with `default-src 'none'`); uploads
  (streamed to the peer, never held in memory); offered downloads (streamed, re-served as `attachment`
  octet-stream); an issue's status/finish/discard; plugin routes whose `session` (query or body) is a peer's, or that carry
  an `X-Grovy-Machine: NAME` header (`grovy.api(path, body, {machine})` sends it for plugin routes: for a route with no
  session, a machine-wide call; the session loses its prefix; unknown machine 404 "no machine named", `session=pc:x`
  with another machine 400). A plugin's own `peer` query param or body field is its own: it passes through untouched,
  locally and through the proxy. The route is sent to the peer's plugin of the same name, so it runs on the machine addressed, never on the hub;
  plugin state (settings, caches, tokens) is per machine. GETs still need `X-Grovy`, and work the same on a gateway
  and on a mixed trunk; new sessions (`POST /api/sessions` with name
  `pc:NAME`), with `/api/projects?peer=pc` and `/api/conversations?…&peer=pc` for the ＋ sheet. **Issues, new projects and
  Report by machine** (`peers.MACHINE_POST`, a string `peer` in the body): `POST /api/issues`, `/api/projects/start` and
  `/api/report` run on that machine and the `name` they return is rewritten to `pc:NAME` (so the page opens the session
  there); `/api/projects/new` waits as long as a clone may take (330 s), `/api/projects/discard` goes to the same machine as
  the `new` (the token is the graft's); `GET /api/issues/projects?peer=` and `GET /api/projects/new?peer=` (the projects
  folder, named in the sheet) list that machine's; the issue and screenshot uploads take `?peer=` (`UPLOAD_ANON`). The
  clone's trust review stays on the graft (it reads that machine's files and presses its trust dialog). A request
  naming a machine that nothing proxied is refused, never run on the hub. A peer's answer keeps
  its status code, its error text gets `pc: ` in front and a machine-readable `code` (a short `[a-z0-9-]` word, e.g.
  `no-plugin`) is kept; a peer that refuses the token gives 502 (never 401, which the
  phone would take for its own login), an unreachable one 502 `pc is offline (last seen …): no tunnel (is grovy peer
  tunnel running on pc?)` (a POST to a peer already `offline`: 503 `pc is offline` at once). Answers are capped at
  16 MB. Requests time out after 20s (plugin routes 35s).
* **Version and capabilities.** Every daemon (normal and trunk-only) answers `GET /api/info` (token and `X-Grovy`; also
  passes a gateway's gate): `{api: 1, version, role: "trunk"|"trunk-only"|"graft", host, plugins: [{name, builtin}], plugins_failed,
  extensions: [{name, on}], terminal}` (`grovylib/info.py`: names and booleans only, no paths or env values). `version` is
  the newest tag reachable from the checkout (`core.version()`, one `git describe` per process, cached: the code on disk
  changes only with a restart); it is null outside a tagged checkout. A `Peer` reads it at connect and on every full
  resync, tolerating failure: a 404/403 (an older grafted grovy) is `info = {api: 0}`, any other failure keeps the last
  answer, and neither fails the refresh. The answer is the peer's word: only a checked `api`, `version` (a short
  tag-like string), plugin names and `plugins_loading` are kept. `Peer.status()` (so `peers[]` in `/api/sessions`, and `grovy peer ls`) carries
  `version`, `api` (null until learned), `plugins` (names; null while unknown: not read, api 0, or still loading) and `skew`: true when the peer is api 0 or both versions are
  known and differ. A gateway shows it, never acts on it: grafts are updated on their own machine (`grovy update`).
  `grovy.machines()` entries carry `version`, `api`, `plugins`, `skew`; `grovy.machineHas(machine, plugin)` is true/false,
  or null when unknown (this machine, older graft, not yet read: callers should try the route, which answers `no-plugin`).
  ⚙ → Machines (`extensions/machines.js`, shown only when a machine besides this one exists) lists the machines and
  opens Machines → NAME (state, version with the skew warning, plugins, that machine's settings); `grovy.machineSettings(fn)`
  lets other code add sections to that sheet, and `grovy.openMachine(name?)` opens it. With other machines, ⚙ → Idle timeout and ⚙ → Model are
  not shown: those settings are in it.
* **Settings by machine (`GET/POST /api/config`).** Every daemon answers `GET /api/config` (needs `X-Grovy`) with a typed
  document keyed by setting name, `{settings: [{key, type: bool|int|choice, value, default, label, help?, min?, max?,
  choices?, free?}], readonly: [{key, label, value}]}`, and `POST /api/config {key, value}` (or `{values: {...}}`)
  validates and applies on that daemon, logging each change. `grovylib/settings.py` is the whole surface, a hard-coded
  allowlist: `idle.on` (the `idle` extension flag, `appearance.set_extension`), `idle.minutes` (1–1440; the idle plugin's
  `config.json`, whose helpers moved into `settings.py` so the plugin's route and this share one validation and file),
  `model.default` (`claude.set_default_model`; `choices` as `/api/model` lists them plus "Claude Code's default";
  `free`: any valid model name is accepted, as ⚙ → Model's "Other"). The values are all validated before any is applied.
  Anything else is `400`; the one-machine screens (⚙ → Extensions, Idle timeout, ⚙ → Model) are the same backends and
  unchanged. `readonly` lists yes/no facts that can't be set from here (terminal consent, a notify command set, a plugins
  folder, `instructions.md` present), never a value or path. The hub proxies `GET /api/config?peer=NAME`, `POST
  /api/config` with `peer` in the body, and `/api/model` the same way (`Peers._get/_post`, the core timeout), also on a
  gateway; without `peer` it answers for itself (a gateway's own document has no settings: it has no sessions). An older
  graft answers `404`, which the sheet shows as "too old to be configured from here". The sheet draws any document
  generically (toggle, number field with bounds, select), the machine's refusal under the field, and the read-only
  items greyed with "change it on that machine with `grovy setup`". This is the transport a declared-schema overhaul
  would keep: it only adds entries.
* **A named machine is never ignored.** A GET carrying `peer=` or a POST with `peer` in its body that no proxy handled (a route
  with no machine form, an unknown name) is refused `404` in the dispatch (`grovyd.unproxied`: "no machine named …", or
  "this can't be sent to another machine" for a known one), after the proxy, for every non-plugin `/api/` route: it must never run on the hub instead (`/api/restart`, `/api/extensions`).
  A plugin route (`/api/x/…`) names its machine with `X-Grovy-Machine` instead, and is refused the same way if that header wasn't proxied.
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
  passes each one to its own `_notify` as `pc:NAME`: `GROVY_NOTIFY_CMD`, and plugins' `notify` callbacks (push). **The hub pushes; the graft's own notify command still runs:** `Store._notify` decides per event, at the moment it fires: if a `?notify=1` subscriber is attached it streams the event and skips only the built-in `push` plugin's `notify` callback on the peer (`plugins.emit(..., skip=("push",))`: the phone subscribes on the hub); the peer's own `GROVY_NOTIFY_CMD` (explicit per-machine config) and every other plugin's `notify` callback still run there, so setting the same command on both machines notifies twice; with none attached (the link is down) everything runs, as unfollowed, so nothing is lost while the hub is unreachable. The flood throttle on the hub is its own (`_may_notify`); the peer's `Notifier` has its own gap. A dead link whose stream the peer hasn't noticed yet still counts as attached: events in that window are streamed into the void. Through the tunnel the peer's end of the stream is a local socket to its `ssh`, which keeps taking writes until ssh gives up on the hub (`ServerAliveInterval=30`, `ServerAliveCountMax=3`: about 90 s). Only its own sessions' events are streamed: a follower drops a `pc:NAME`, so a hub that is itself followed (a gateway in front of a trunk with grafts) notifies its peers' events itself. After the link was down, a session that now waits on you and didn't before gets one "needs you (while the
  link was down)" notification, and one that was working then and is idle or in error now gets "finished"/"failed (while
  the link was down)", read from the peer's state. At most 20 per peer per minute of each class are passed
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
* **Trust: remote configuration.** What the hub can change on a peer is only the allowlist in `grovylib/settings.py`
  (`/api/config`, plus `/api/model`), each value validated by the peer's own daemon and logged there; nothing is a
  pass-through of keys. **Never settable remotely:** `GROVY_TERMINAL` (the terminal consent), bind/port/TLS/token,
  `GROVY_NOTIFY_CMD`, `GROVY_CLAUDE`, the plugins folder, `instructions.md`, `custom.css`/`custom.js`, HOME and the state
  dir: each runs code or injects prompts, so they change only with `grovy setup` on that machine and are shown, at
  most, as yes/no. `grovy setup` for a graft asks about the terminal with the default No.
* **`grovy config` (break-glass).** `grovy config` lists this daemon's settings (key, value, allowed range or choices)
  and the read-only items; `grovy config KEY` prints one value; `grovy config KEY VALUE` sets it. The CLI reads the
  typed document, parses VALUE by the setting's type (bool on/off/true/false/yes/no/1/0, int, choice text) and sends
  it to the daemon's socket (`config` message, allowed on a gateway), which runs the same `settings.apply` as
  `/api/config`: same validation, and the change is logged (`from grovy config`). A stopped daemon is reported, never
  worked around. `grovy config MACHINE: [KEY [VALUE]]` (or `MACHINE:KEY`) does the same on a graft from the hub through the hub's link to
  it (`GET/POST /api/config` with that peer's token, as `remote.py` does for sessions); on a graft `grovy config trunk:`
  runs `grovy config` on the trunk over ssh. Only the allowlist is reachable this way, so it is no wider than the phone.
* **Trust: browser-only routes on a graft.** A graft refuses the page, login, cookie and the page-settings POSTs even
  with the token ("Headless graft"), and accepts only a Bearer token: a token that leaked through the trunk's page or
  the tunnel can't open a browser session on the graft, only drive its API as the hub already can.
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

## Headless graft

A graft is managed from its trunk, so its own grovy serves no phone page (the trunk's page reaches everything through
the proxy: routes by `peer=`, `/api/info`, `/api/config`, ⚙ → Machines; `grovy config` is the break-glass).

* **On/off.** `core.graft()`, the mirror of `trunk_only()`: `GROVY_GRAFT=1` (`0`: off, whatever the file says), else the
  file `graft` in the config folder. `grovy setup` with role graft writes it (and the record says `headless`); setup with
  any other role removes it, so it is never there together with `trunk-only` (`--trunk-only --role graft` is refused,
  and a gateway ignores it: `GRAFT = core.graft() and not TRUNK_ONLY`). `grovy cleanup` removes it. The daemon reads it
  once at start, so setup restarts the service when it changes. Without the marker (one machine, a trunk, a graft set up
  before this existed) nothing changes; such a graft goes headless when setup is run on it again. The graft's setup also
  no longer writes `custom.css`/`custom.js` templates (nothing would serve them).
* **Refused** (`grovyd.HEADLESS = GRAFT and GROVY_GRAFT_UI != "1"`): `GET /` (with or without `?token=`: no cookie is
  ever set), `/assets/`, `manifest.webmanifest`, `/sw.js` answer `403` with "This machine is managed from its trunk; its phone
  page is off. GROVY_GRAFT_UI=1 turns it back on." (sent before any login, so it names no host); `POST /api/login-link`, `/api/theme` and
  `/api/extensions` answer the same as JSON, even with the token. The login page is therefore never shown, and custom.css/js,
  themes and the extension list are only ever inlined in that page.
* **Bearer only.** `_authed` ignores the cookie in this mode: no browser session can exist, so the token as
  `Authorization: Bearer` (what a hub's `Peer` sends for every request, including `/s/pc:…`, `/p/pc:…` and the event
  stream) is the only way in. Kept: the token-protected API, `/api/events`, `/p/<id>`, `/xfile/<id>`, `/s/<token>` (a
  hub proxies the pre-login `/s/pc:` there), attachments and images, the hook socket, the terminal relay (if consented), plugin routes.
* **Also.** `GET /api/info` says `role: "graft"` (also with `GROVY_GRAFT_UI=1`). No update-check thread (the trunk shows
  version skew). `grovy url`, setup's finish screen and "show the login link" print that it is managed from the trunk
  instead of a link or QR code; `grovy doctor` says so too. Which of them applies is asked of the running daemon (the socket `status` reply has `headless`, as the daemon read its own unit's `GROVY_GRAFT_UI`); only with no daemon running does the shell's own environment and the marker decide (`install.headless_note`).
* **Limitations.** The listener is still a loopback TCP port. Read by the CLI from the marker or its own environment, so
  `GROVY_GRAFT_UI=1` set only in the unit isn't seen by `grovy url` (which then still says there is no link).

## Trunk-only (gateway)

A trunk with no sessions of its own, for a tiny always-on VM that only fronts other machines' grovy. It needs Python 3.11
(and the `openssl` command, which the push plugin signs with) and nothing else: no tmux, no `claude`.

* **On/off.** `core.trunk_only()`: `GROVY_TRUNK_ONLY=1` (`0`: off, whatever the file says), else the file `trunk-only` in
  the config folder, which `grovy setup` (`--trunk-only`, or the "Gateway" answer) writes so the CLI and the daemon
  agree; `grovy cleanup` removes it (the record says `trunk_only`; it looks in the home setup ran with), and setting up a
  normal trunk, or a graft, again takes it off. The daemon reads it once, when it starts, so setup restarts the service
  whenever the answer changes (a running daemon would otherwise keep the old mode: a trunk-only one refuses every hook,
  so the sessions a normal trunk then starts would be blind). Setup then checks only Python (and warns, without
  stopping, when `openssl` is missing). The same blindness is why it warns when it turns a computer with running grovy
  sessions into a gateway: they run on, unlisted, with every hook refused.
* **No tmux.** A gateway needn't have it: on a gateway (`core.trunk_only()`), `tmuxctl.tmux_managed()` takes a missing
  tmux for no sessions, so `grovy ls`, `grovy cleanup` and the "is NAME here?" question of `grovy kill NAME` work, and
  `grovy doctor` skips the tmux and claude checks. Anywhere else a missing tmux still raises: read as "no sessions", it
  would make `reconcile` mark every running session exited.
* **Nothing local is loaded.** `grovyd.py` imports `store`, `sessions`, `manage`, `tmuxctl`, `claude`, `terminal`,
  `projects`, `oom`, `newproject`, `commands` and `update` only when the flag is off, and builds a `TrunkStore`
  (`grovylib/trunk.py`: the live-stream subscribers and `_notify`, which is all `Peers` and the push plugin use) instead of
  `Store`. `grovy serve` goes straight to `grovyd` from `grovy.py` (as `hook` does), not through `cli.py`, which imports every session module; `tests/test_trunk.py` runs both `import grovyd` and `grovy.main(['serve'])` in a fresh Python and asserts none of them is in `sys.modules`. There is
  no reconcile, steps-tail or update-check loop. `states.session_order` (not `store`) sorts the merged list.
* **Refusals.** After peer proxying (a `pc:NAME` route still works), the HTTP layer answers only `TRUNK_GET` (page, session
  list, event stream, page list), `TRUNK_POST` (settings, login link, client errors, restart), canned answers for
  `/api/permissions` and `/api/update`, and `/api/x/…` plugin routes (a gateway loads only `push` and `unread`, so any other plugin without `X-Grovy-Machine` or a `pc:` session is `404`
  with `"code": "no-plugin"`); everything else, and uploads, terminals and
  the report/issue uploads, is `403 "this is a trunk-only grovy…"`. The Unix socket answers only `status`, `peers` and `config` (`grovy config`); a hook
  or any other message gets the same refusal (never a hang). The CLI refuses `new`, `resume`, `attach`, `kill`, `rename`,
  `forget`, `logs`, `page`, `x`, `image`, `note`, `show`, `progress`, `tail` for local names; `MACHINE:NAME` goes on as
  usual. `GET /api/sessions` carries `trunk_only: true`: the page's New session then starts on the first online runner and
  doesn't offer this machine.
* **Page.** The extensions that act only on the machine whose page it is (`updates`: no remote update, decided;
  `grovyd.TRUNK_HIDDEN`, by the name the extension registers, `ext_name()`, not its file name) aren't sent to a gateway's
  page, so they're not in ⚙ → Extensions either; the ones that have a machine path are sent. Machine settings are the
  allowlisted `/api/config` above, never a pass-through. The page gets `<meta name="grovy-trunk-only">` and
  `grovy.trunkOnly`: there is no ⚙ → Model there, it is in ⚙ → Machines (each machine's model is its own; the new-session picker asks
  the chosen machine, `/api/model?peer=`); **Idle** is sent too (and on, since `appearance.default_off()` is empty on a
  gateway): its ⚙ entry is hidden wherever other machines exist and Machines can open (one entry, not three opening
  the same sheet): Machines → NAME is where the switch and the timeout are that machine's, and the sweep keeps
  running on the machine with the sessions, never as a remote kill; GitHub's inbox (⚙ → GitHub pull requests, Alt+G) asks every
  runner, and ⋯ → GitHub on a runner's session is proxied. New issue, New project and Report are sent: they show a
  *Machine* choice (`grovy.machineBar`, starting at `grovy.defaultMachine()`: the first online runner on a gateway, this
  computer on a trunk; no choice with one machine) and send the machine with every call (`peer=`, or `X-Grovy-Machine` on plugin routes). ⚙ → Help's topics tagged `needsSessions`
  (none today) would be left out, and ⚙ → Notifications' HTTPS hint says "this gateway's computer".
* **Plugins.** Only the built-in `push` and `unread` are loaded (`Plugins(only=("push", "unread"))`), never the user's own
  folder: they act on local sessions. Push still gets the notifications peers send up, and Unread the state changes
  of their sessions (see "Unread").
* **Cost.** Measured (Python 3.14, fresh state): about 32 MB RSS and 4 threads, against 34 MB and 6 for a full daemon with
  no sessions. The saving is small: the interpreter, `http.server`/`ssl` and the page (~0.65 MB of HTML/JS held for serving)
  dominate. A running full daemon grows with session history; a gateway doesn't. Each runner adds one `sshd` connection
  and one event-stream thread.
* **Limitations.** Not hardened: it relies on not loading the code, not on the OS (a systemd sandbox would be extra).
  HTTPS is the sysadmin's (`GROVY_TLS_CERT`/`KEY`).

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
  on the next pass. systemd fails the whole call if any listed PID has exited (an SDK session lists the runner and claude's children, which come and go), so it is retried with a fresh child list and then with the pane's process alone; a session whose shielding still failed is not marked done (`oom_pid` unset) and the next pass tries again, up to `manage.OOM_TRIES` passes (the warning is printed once). Without `busctl`/`journalctl` or a user manager, nothing is done.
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
| Claude dies at once on start (bad flag, unresolved `--resume` id, a `GROVY_CLAUDE` wrapper that fails its own setup) | the tmux session is already gone before `start_session` tags it, so `set-option` would fail with "no such session"; that's swallowed (only a tagging failure on a still-live session is raised) and `check_started` reports "claude exited immediately; to see why run: …" instead; `Store.create` then forgets the registry entry that start had already written (the name was free, so it is that failed start's), so no ended session is left in the list holding the name |
| resumed with a new Claude session_id | `SessionStart` updates the id; history stays under the grovy name |
| prompt while busy | queued, typed after `Stop` |
| two clients send prompts | each is queued (under a lock) and delivered one at a time, in order |
| two clients answer one permission | first wins, the other gets 409 |
| malformed hook JSON | ignored with a stderr diagnostic; exit 0; Claude unaffected |
| hook fires, daemon down | event lost (state will show stale/unknown until the next event); permission → terminal |
| truncated event log | bad lines skipped; a newline is added so the next record isn't corrupted |
| duplicate hook delivery | identical payloads are deduplicated (except permission requests, which are each a live hook) |
| you type in the terminal while the page is open | hooks report it like any other prompt; the page follows |
| a peer's tunnel drops (PC asleep, network change) | its sessions show `unknown`, "pc is offline (last seen …)" on the home screen for its first hour (`OFFLINE_WARN`; one offline longer, or never
  seen, is shown only in ⚙ → Machines and the new-session machine list), actions answer 502; the PC keeps working on its own; the tunnel and the hub reconnect by themselves and the hub re-fetches everything |
| a peer's grovyd restarts | the stream ends: offline, then online with a fresh list once it's back |
| the hub's grovyd restarts | the peer is unaffected; the hub reconnects at start (peers.json is read then) |
| stale socket left on the hub | removed by `grovy peer tunnel` before each connect |
| a peer's token changed | stream answers 401: offline with "wrong token?"; actions say to run `grovy peer token` / `grovy peer add` again |
| peers.json readable by others | refused whole (logged, and shown by `grovy peer ls`) |

## Known limitations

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
* **Workspace trust (Terminal sessions).** Claude holds back *all* hooks until a new folder's trust dialog is accepted. ＋ → New project
  answers it for the projects it makes; for any other git repo you haven't opened in Claude before, `grovy attach`
  once and accept it. Until then the session shows `starting`. The phone only offers folders that won't hit the
  dialog. Answering it relies on the dialog's wording: if a Claude Code update changes it, grovy presses nothing and
  says to answer in the terminal. A clone left on the trust sheet when the daemon restarts stays on disk.
* **After answering a dialog in the terminal**, state can be `unknown` until Claude's next hook event
  (e.g. its `idle_prompt` notification); see the "type anyway?" confirmation above.
* Not every dialog emits `PermissionRequest` (e.g. MCP elicitations; plan approval does, see "Plan mode"). Those show as
  "needs input in terminal" at best. The page doesn't pretend to handle them.
* Events emitted while the daemon is down are not replayed.
* **Peers** (other machines, see "Other machines"):
  * `/btw` (`POST .../side`) is proxied like the other session verbs (`SESSION_POST`), on a mixed trunk and a gateway.
  * ＋ → New issue, ＋ → New project and Report run on the machine chosen in their sheet (see `peer=NAME` above); the new-session
    empty state names the machine ("On pc, run claude once…"). ⚙ Settings (Extensions, Theme, the login link), `custom.css`/`custom.js` are the hub's.
  * The hub's plugins see peers' sessions through `notify` and `grovy.on("state")` (diffed from each fresh list, see
    "Unread"); `grovy.on("event")`, `grovy.sessions()`, `grovy.session()` and `grovy.send()` cover local sessions only. The hub's
    `grovy` command reaches a peer's sessions as `grovy attach|logs|kill|resume|forget|rename|new pc:NAME` and `grovy ls`
    (`grovylib/remote.py`, straight through the peer's socket; `attach` needs the peer's terminal consent); the
    session-side tools (`x`, `page`, ...) are local.
  * A POST to an `offline` peer (its event stream is down) is answered at once with `503 "NAME is offline"` instead of
    waiting `REQUEST_TIMEOUT` (20 s); nothing is queued. A `stale` or `connecting` peer is still tried (its stream is up:
    an Allow or an Interrupt may get through), as are GETs. A peer's page (`/p/pc:ID`) of an offline peer is a
    `503 "NAME is offline."`, not "This page was deleted.".
  * A proxied plugin route (`/api/x/...?session=pc:...`) gets `PLUGIN_TIMEOUT` (35 s), above the 25-30 s the plugins allow
    themselves (git push, GitHub, Overleaf); the core API keeps 20 s.
  * `GET /api/sessions` carries `problems` (what is wrong with `peers.json`: unreadable, group/world-readable, bad entries)
    next to `peers`, whenever the file had any; the page shows them as warning lines in the list and the new-session sheet.
  * While the link is down the peer notifies on its own machine (its `GROVY_NOTIFY_CMD`, its push) but the hub does not
    hear it; on reconnect the hub makes up, from the peer's states then and now, "needs you" for a session that waits now
    and didn't, and "finished"/"failed" for one that was working and is now idle/in error (no event cursor: a session
    that finished and started again during the gap, or a turn finished in an idle session, isn't told).
  * Timestamps are the peer's: the clocks are assumed in sync (NTP). The phone keeps the hub's clock offset.
  * A peer running an older grovy works, without its notifications (it ignores `?notify=1`).
  * A peer's shared page link goes through the hub and works only while the peer is reachable.
  * No TLS on the hop from the hub's socket to the peer's grovyd: ssh carries it; `tls: true` is for a peer whose grovyd
    only serves HTTPS, unverified.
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

1. `grovy serve` in one terminal; `grovy new demo /tmp/demo -- --permission-mode default`. If it stays
   `starting`, `grovy attach demo` and accept the trust dialog.
2. Open the page and check that `demo` becomes `idle`.
3. Send `Reply with exactly: pong` plus a second line containing `"quotes"` and `$HOME`. Expect a `queued`/typed
   bubble, then the user bubble from `UserPromptSubmit`, then `pong`.
4. Send `Use the Bash tool to run: touch x`. Expect a permission card with the exact command and the
   dialog also visible in `grovy attach demo`. Tap **Allow once** and confirm the file exists.
5. Repeat with `rm x`, but answer **No** in the terminal. The card should disappear (`expired`).
6. Stop the daemon mid-permission. The terminal dialog should remain answerable. Restart the daemon; the session is still there.
7. Close SSH, reopen, `grovy attach demo`.

Steps 1–5 were run against Claude Code 2.1.325 during development.
