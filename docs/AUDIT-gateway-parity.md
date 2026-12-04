# Audit: one-machine vs gateway + grafts parity

Standalone report. A future agent with only this file and the repo should be able to act on it.
Audit date: 2026-12-04, branch `gateway`, HEAD c48811f. Read-only audit: nothing was run, no file changed except this one.
Line numbers are from that HEAD and may drift; re-grep the symbol before editing. "Verified" = read in code; "inferred" = reasoned, not read or run (see appendix, section 8).

---

## 1. Purpose, requirements, terminology

### 1.1 User requirements (verbatim intent)

Using grovy from a trunk-only / gateway machine means that a number of features, especially those from integrations, work less well than on a one-machine grovy. Examples:

1. GitHub: listing PRs.
2. Worktrees: cannot create or delete a worktree from the gateway; all worktrees are listed in the project selection list. The extension basically does not work at all.
3. Idle: very odd UX from the gateway; you must connect to the graft's UI to set it up.

Requirements:

- **R-a** A graft grovy must not expose a phone UI.
- **R-b** Every graft must be configurable from the gateway UI (e.g. list of enabled extensions).
- **R-c** Feature parity between a one-machine grovy and a gateway + grafts network.

Config is contentious: e.g. an idle timeout may be wanted per machine. The user thinks the plugin/extension configuration mechanism needs an overhaul: a unified config UI, with each extension telling the core which config is global and which per-machine. The user is happy to defer that overhaul to a later iteration if that is better.

This document is step 1: the audit.

### 1.2 Terminology

| term | meaning |
|---|---|
| trunk | the hub grovyd that serves the phone UI |
| graft | a peer machine running its own grovyd; the trunk shows its sessions as `NAME:...` / `pc:NAME` (`grovylib/peers.py`, `tunnel.py`, `graft.py`) |
| gateway | a trunk-only daemon (`GROVY_TRUNK_ONLY=1` or a `trunk-only` file in the config dir; `core.trunk_only()`, `grovylib/trunk.py` `TrunkStore`): no sessions of its own, only grafts' |
| one-machine grovy | a single trunk that also runs sessions locally (no peers) |
| mixed trunk | a trunk with local sessions and grafts |

---

## 2. Architecture today

### 2.1 Components

- **Graft** = a full, unmodified `grovyd` on `127.0.0.1:PORT`, own token, plain HTTP, full phone UI. `grovy setup` role graft calls `plan_trunk("127.0.0.1", port, False, ..., role="graft", terminal=term)` plus `graft.plan` (`grovylib/setupflow.py:472-495`, plan call at :485). `role` is only recorded in `$STATE/setup.json` (`setupflow.py:69, 288`; `install.update_record`); the daemon never reads it. `grep graft grovyd.py` finds nothing. The only runtime role switch is `core.trunk_only()` (`core.py:24-29`), the inverse case.
- **Tunnel**: graft runs `ssh -N -R TRUNKSOCK:127.0.0.1:PORT` to the trunk (`tunnel.py:151`, options `ServerAliveInterval=30`, `CountMax=3` at :111). The graft token is piped to `grovy peer add` on the trunk (`graft.py:~214-229`). The trunk's key line is `restrict,port-forwarding,permitopen/permitlisten=127.0.0.1:9,command=...` (`graft.py:~224`).
- **Trunk side** `Peers` (`grovylib/peers.py`): talks HTTP over the Unix socket with `Bearer <graft token>` from `~/.config/grovy/peers.json` (fields: socket, token, tls only; `peers.py:103-150`). Per peer: `_stream_loop` (`GET /api/events?notify=1`, `STREAM_TIMEOUT=45`, peers.py:50) and `_refresh_loop` (refetch `/api/sessions` and `/api/pages` per hint and every 60 s). States connecting/online/stale/offline; non-online sessions are listed as `unknown`, `accepts_input` false (`listed()`, peers.py:558). `Peer.status()` = `{name,state,last_seen,error}` only (peers.py:554-556; `Peers.status()` 843-845 adds `problems`, see G-21).
- **Machine identity is never stored**: it is recovered from the `NAME:` prefix of a session name/id (`Peers.target`, peers.py:873), from `?peer=NAME` on exactly `/api/projects` and `/api/conversations` (`_get` peers.py:919-927), or from the prefix in `body.name` for `POST /api/sessions`.
- **Gateway** (`TrunkStore`, `grovylib/trunk.py`): `sessions={}`, `list_sessions()=[]`, `list_pages()=[]`, `shared_page_html()=None`, `refuse()`=403. `TrunkStore._notify` (trunk.py:35-48) re-sends peer notifications through the gateway's own notifier/plugins. Plugin host loads only `push` (`Plugins(only=("push",))`, grovyd.py:1253; user plugins skipped when `only` set, `plugins.py:~283`). `SockHandler` refuses everything but `status`/`peers` (grovyd.py:60-62). `tmuxctl.py:33` skips tmux on trunk-only.
- **Page**: `load_index()` (grovyd.py:190-222) inlines `extensions/*.js` after `index.html`'s script, then `custom.js`, each with its own CSP hash. On a gateway it drops `TRUNK_HIDDEN` (grovyd.py:237: `idle, issues, report, update, projects`; filter at :210) and adds `<meta grovy-trunk-only>` which becomes `grovy.trunkOnly` (index.html:3224, 3444). Extension on/off list is injected as `<meta grovy-off>`.
- **Extension registration**: `grovy.extension(name, setup, {about})` (index.html:~3430-3444). No fields for: needed plugin, scope (machine/session/trunk), config. Coupling is by convention only (extension JS hard-codes `/api/x/<plugin>/...`).
- **Plugins** (`grovylib/plugins.py`): built-ins `plugins/{doc,git,github,idle,overleaf,push,rewind,share,worktrees}.py`, plus user `~/.config/grovy/plugins/*.py`. `Api` has `config_dir()` (plugins.py:188) and `data_dir()` (:230-234, `$STATE/plugins/NAME/`), both of the local daemon, and no config/settings API. `Api.extension_on(name)` (plugins.py:176-180) reads local `appearance.extensions_off()`; its only caller is `plugins/idle.py:77`. Routes are `/api/x/PLUGIN/PATH` (`PLUGIN_PATH` in grovyd.py), GET requires the `X-Grovy` header, `ROUTE_TIMEOUT=30` (plugins.py:29). Plugin events (`event`, `state`, `sessions()`, `send()`) cover local sessions only; a hub's plugins see peers only through `notify`.
- **Settings storage**: `appearance.py:55-100` (`extensions-off.json`, `extensions-on.json` in `core.state_dir()`, `DEFAULT_OFF={"idle"}` at :60, `theme.json`); model default `model.json` (`claude.py`); plugin data dirs; `~/.config/grovy/{worktrees.json,instructions.md,custom.css,custom.js,themes/,plugins/}`; env vars (`core.env`) set in the systemd unit.

### 2.2 Dispatch order (grovyd.py)

`do_GET`: public routes -> `store.peers.shared` (pre-login `/s/pc:`, ~560-563) -> auth -> `store.peers.handle_get` (~572-575) -> gateway gate (:577: `if TRUNK_ONLY and path not in TRUNK_GET and not PLUGIN_PATH.fullmatch(path)` -> canned or refuse) -> local routes. `_route_post`: `store.peers.handle_post` -> gate (:866-867) -> local routes. Uploads (`Http._upload`) check the peer target first (`upload_target`, ~810-816), then refuse on TRUNK_ONLY (:816, 832, 847). Constants: `TRUNK_HIDDEN` (:237), `TRUNK_GET={/,/api/sessions,/api/events,/api/pages}` (:238), `TRUNK_CANNED={/api/permissions:[], /api/update:{enabled:False}}` (:240), `TRUNK_POST={client-error,login-link,extensions,theme,restart}` (:241). `PLUGIN_PATH` always passes the gate (:230).

Peer regex whitelists (`peers.py:773-783`): `SESSION_GET` (detail, history, pages, commands), `SESSION_POST` (`prompts|rename|restart|resume|kill|forget|interrupt`, :780), `ISSUE_GET/ISSUE_POST` (finish|rebase|discard), `ID_POST` (:782: permissions decision/choose, prompts cancel, pages share/delete), `FILE_GET`, `PAGE_GET`, `XFILE_GET`, `UPLOAD`, `PLUGIN` (:779). Plugin routes are proxied only when GET query has `session=pc:x` (and `X-Grovy`; peers.py:979-989) or POST body has a string `session` with a peer prefix (:1061-1066). Answers pass through verbatim (no rewrite function), timeout is the 20 s default (`REQUEST_TIMEOUT`, peers.py:49).

### 2.3 Route table

Legend: L = local daemon, P = proxied by prefix, Pq = proxied only with `?peer=`, Ps = proxied only if request carries a `pc:` session, M = merged local + peers, R = refused (403) on a gateway, C = canned on a gateway.

| route | one-machine | gateway / trunk with grafts |
|---|---|---|
| `GET /` | L | L (gateway minus TRUNK_HIDDEN); a graft serves the full UI |
| `/assets`, `/manifest`, `/sw.js` | L | L public |
| `/s/<hex>` | L | gateway 404; `/s/pc:TOKEN` P pre-login |
| `GET /api/sessions`, `/api/pages` | L | M (+peers status, trunk_only flag; **not** `problems`) |
| `/api/events` | L | L stream with `pc:` hints |
| `/api/permissions` | L | gateway C `[]` |
| `/api/model` GET/POST | L | L, R; **no peer path** |
| `/api/projects`, `/api/conversations` | L | L, Pq (`?peer=`); `/api/projects` R without peer |
| `/api/projects/new\|start\|discard`, `/api/issues`, `/api/issues/projects`, `/api/issues/attachments`, `/api/report*` | L | L, R; **no peer path** |
| `/api/issues/<n>` GET, `/finish\|rebase\|discard` | L | P (but `issues.js` hidden on gateway) |
| `/api/update` | L | L, gateway C `{enabled:False}` |
| `/api/sessions/<n>`, `/history`, `/pages`, `/commands` | L | P |
| `/api/sessions/<n>/{prompts,rename,restart,resume,kill,forget,interrupt}` | L | P |
| `/api/sessions/<n>/side` | L | **not proxied** (gateway 403, mixed trunk 404) |
| `/api/sessions/<n>/screen`, `/terminal`, `/api/shell` | L | L, R; CLI goes direct to the graft socket (`remote.py`), needs `GROVY_TERMINAL=on` on the graft |
| `POST /api/sessions` | L | P if `name` prefixed, else L (R) |
| `/api/permissions/<id>/{decision,choose}`, `/api/prompts/<id>/cancel`, `/api/pages/<id>/{share,delete}` | L | P by id |
| `/api/attachments\|images`, `/xfile/<id>`, `/p/<id>` | L | P (images capped 16 MB) |
| `/api/x/<plugin>/<route>` | L | Ps, else L (gateway: only `push`, others 404) |
| `/api/extensions`, `/api/theme`, `/api/login-link`, `/api/restart`, `/api/client-error` | L | L on **every** daemon, never forwarded |
| socket `hook, statusline, rename, live, page, plugin, refresh` | L | local only (R on gateway) |

### 2.4 Structural facts (the heart of the matter)

1. Only names/ids with a prefix, plus `?peer=` on two routes, cross machines. Everything machine-scoped without a session (model default, extension toggles, idle config, worktree list/create/remove, GitHub inbox, update, issue/project creation) has no routing key and hits the local daemon (empty on a gateway).
2. Per-machine config lives only in each daemon's state/plugin data dir and is editable only through that daemon's own routes/UI. `peers.json` holds only socket/token/tls.
3. The plugin `Api` and `grovy.extension` have no config declaration.
4. The trunk's view of a graft is a polled cache; hub plugins see peers only through `notify`.
5. Docs already admit much of this: `docs/DESIGN.md` trunk-only ~1867-1909, peers limitations ~1984-1998, worktrees :1368-1370; `NOTES-peers.md` next steps.

---

## 3. Executive summary

### 3.1 Root-cause themes

- **T1. Routing keys on session name only.** Plugin routes and settings have no machine address. (G-01, G-02)
- **T2. Roles exist only at setup time.** A graft is an ordinary daemon; no headless mode; no daemon-side concept of "grafted". (G-03, G-17)
- **T3. Config is per-daemon files with no remote channel, no schema, no scope.** Extension on/off conflates page visibility (gateway's) with plugin activation (machine's). (G-02, G-04, G-18)
- **T4. Extensions are hidden by a hand-written denylist** (`TRUNK_HIDDEN`) or silently bail out (`ctx.machine`, `trunkOnly`) instead of being machine-aware. (G-04, G-05, G-06, G-08, G-15)
- **T5. No capability/version handshake**, so skew is discovered by 404 strings. (G-16)
- **T6. Proxy is a hand-maintained, untested whitelist** with mismatched timeouts and no answer rewriting for plugins. (G-10, G-11, G-12, G-13, G-24)

### 3.2 Top gaps, ranked

| rank | ID | gap | severity |
|---|---|---|---|
| 1 | G-01 | machine-scoped plugin routes cannot address a graft (blocks worktrees, GitHub inbox, idle) | blocker |
| 2 | G-02 | no remote settings channel: nothing on a graft is readable/writable from the gateway | blocker |
| 3 | G-03 | graft serves the full phone UI and login (R-a) | major |
| 4 | G-04 | extension enablement per daemon, page/daemon halves conflated, hard-coded hide list | major |
| 5 | G-05 | Idle unusable from the gateway (user example 3) | major |
| 6 | G-06/G-07 | Worktrees step disabled for grafts and worktrees leak into picker (user example 2) | major |
| 7 | G-08 | GitHub inbox absent on gateway (user example 1) | major |
| 8 | G-15 | issues / new project / report have no machine path | major |
| 9 | G-16 | no version/capability handshake; update invisible | major |
| 10 | G-17 | notifications doubled/lost | major |
| 11 | G-18 | no global-vs-per-machine scope model (R-d, deferrable) | major |
| 12 | G-19 | trust: remote config widens boundary | major (constraint) |
| rest | G-09..G-14, G-20..G-25 | proxy details, offline semantics, diagnostics, tests, docs | minor |

Key insight: G-01 (a machine selector for plugin routes) and G-02 (a graft-side config API proxied by machine) unlock most of the user's examples. G-03 (headless graft) must land **after** them, because today the graft's own UI is the only way to configure it.

---

## 4. Gap catalogue

Format: severity; one-machine vs gateway; evidence; root cause; fix direction. All verified by reading code unless marked (inferred).

### G-01 Machine-scoped plugin routes have no routing key (blocker)

- One machine: `/api/x/<plugin>/<route>` runs on the one daemon with or without a session: worktrees list/create/remove (take `path`), GitHub `inbox`, idle `config`.
- Gateway: `Peers._get/_post` proxy plugin routes only if `session=pc:x` / `body.session` is prefixed (peers.py:979-989, 1061-1066). Otherwise they fall to the gateway's own registry (only `push`) and 404 (plugins.py:~370-373). On a mixed trunk the hub's own plugin answers against the hub's filesystem (inferred). In practice the gateway page avoids these calls (worktrees.js:40 skips for `ctx.machine`; github inbox gated on `!grovy.trunkOnly`, github.js:830; idle hidden), so the user sees missing features, not errors.
- Precedent: `?peer=NAME` already exists for `/api/projects` and `/api/conversations` (peers.py:919-927; `Peers.query` strips `peer`).
- Fix: accept `peer=NAME` (query for GET, body for POST) on `/api/x/*` in `Peers._get/_post`, keep requiring `X-Grovy`, forward unchanged; teach `grovy.api` an explicit machine option (e.g. `grovy.api(path, {machine})`); give unknown plugin a distinct structured error (see G-09). Graft needs no change. Prefer one generic mechanism over per-plugin hacks.

### G-02 No remote settings/config channel (blocker)

- One machine: Extensions, Theme, Model, Update, Restart, login link all act on the one daemon.
- Gateway: `/api/extensions`, `/api/theme`, `/api/login-link`, `/api/restart` are in `TRUNK_POST` and act on the gateway only (grovyd.py:241, handlers ~889-909); `/api/model` and `/api/update` are refused/canned. Nothing in peers.py forwards any of them. `DESIGN.md:~1897-1899`: "settings aren't passed on to the machines".
- Fix: add a small authenticated graft-side config API (e.g. `GET/POST /api/config`: extensions on/off, model default, declared plugin settings; plus read-only effective values) with validation on the graft, and a gateway proxy by machine (`?peer=` or `/api/m/NAME/...`) restricted to an explicit allowlist. Reuse `appearance.set_extension`, `claude.set_default_model`, idle config as backends so the one-machine path is unchanged. Older grafts answer 404 = unsupported (needs G-16). Gateway renders a per-machine settings sheet with a machine switcher.

### G-03 A graft serves the full phone UI, login and token cookie (major; requirement R-a)

- Gateway: a graft binds loopback TCP and serves `/`, assets, manifest, `sw.js`, login page, cookie login, `/api/login-link` (grovyd.py:~538-585, 889), all extensions, update check, notifier, push. `grovyd.serve()` (~1196-1307) is role-blind. `_setup_graft` also writes custom.css/js templates and `finish_trunk` is reachable on a graft via "show login link" (setupflow.py:~429). `DESIGN.md:1745-1748` currently calls the graft's own phone link a feature (documented choice to reverse). `current()` infers role from the tunnel unit existing (setupflow.py:69).
- The hub needs only the API, `/p`, `/xfile`, `/s`, `/api/events` from a graft, never `/`.
- Fix: a graft/headless mode written by setup and read once at start (marker file like `trunk-only` plus env override, `core.graft()`-style; removed by `grovy cleanup`; `examples/grovy.service` kept in sync). In that mode refuse `/`, assets, manifest, `sw.js`, login/cookie, `/api/login-link`, `/api/theme`, `/api/extensions` with a short "managed from the trunk" answer; keep token-protected API, SSE, hook socket, terminal relay, plugin routes. Skip local notifier/push/update check (G-17, G-16). `grovy url`/QR/doctor print no phone link for a graft. Keep an escape hatch for debugging. Order: only after G-01/G-02/G-16 and a break-glass CLI (G-22). Optional later: graft listens on a 0600 Unix socket instead of loopback TCP (tunnel `-R TRUNKSOCK:LOCALSOCK`; `client_address[0]` uses at grovyd.py:409, 479, 887, 995, 1128 need a fallback), removing the port (setupflow.py:478 `ask_port`).

### G-04 Extension enablement is per daemon, conflates page and daemon halves; hide list hand-written (major)

- One machine: toggling in settings hides the page JS and (for idle only) gates the plugin.
- Gateway: gateway toggles its own files only; a graft's plugins read the graft's list; `idle` can only be switched on in the graft's UI. `TRUNK_HIDDEN` uses file basenames while the toggle uses registered names (`update.js` registers `updates`, update.js:8). Worktrees, git, github, doc, overleaf still ship to the gateway page though their plugins are not loaded there; each decides by its own guard. `help.js:20-24` still advertises features hidden on a gateway. `DEFAULT_OFF={"idle"}` is hard-coded in appearance.py:60.
- Root cause: no manifest on `grovy.extension` (needs plugin, scope machine|session|trunk, config scope).
- Fix: add optional manifest `grovy.extension(name, fn, {about, needs, scope, config})` (backwards compatible); derive `TRUNK_HIDDEN` from it plus per-machine capabilities (G-16); split page-side visibility (gateway decides) from plugin-side activation (per machine, edited via G-02); `DEFAULT_OFF` declared by the extension.

### G-05 Idle cannot be enabled or configured from the gateway (major; user example 3)

- One machine: Settings -> Extensions -> Idle on, then home menu "Idle timeout" (`extensions/idle.js:8-22`) -> `/api/x/idle/config` (`plugins/idle.py:53-71`, `{"minutes": 1..1440}` default 30, in `data_dir()/config.json`); sweep thread every 60 s gated by `extension_on("idle")` (:77), fresh clock on switch-on (`due()` :46-48), `Store.stop_if_quiet`.
- Gateway: `idle` is in `TRUNK_HIDDEN`, so no toggle and no menu; graft's plugin is off by default and both switch and timeout are editable only on the graft's UI; route has no session so G-01 applies. Sweep skips sessions with `s["machine"]` (idle.py:36-39), so a mixed hub never idles a graft's sessions and the UI does not say "this machine only".
- Fix: keep sweep and stop logic on the graft (it needs the Store and re-checks under its lock; never add a remote kill). Expose on/off and minutes via G-01/G-02, un-hide `idle.js` with a machine picker (or global default + per-machine override). Name the machine in the UI. Scope: per machine, optional global default.

### G-06 Worktrees extension does nothing for grafts (major; user example 2)

- One machine: step in new-session flow lists main checkout, worktrees, "+ New worktree", "Remove a worktree" via `/api/x/worktrees/list|create|remove` (`plugins/worktrees.py`), validated against local `trusted_projects()`, sessions and `~/.config/grovy/worktrees.json`.
- Gateway: `extensions/worktrees.js:40-41` `if (ctx.machine) return null`, and every gateway session has `ctx.machine`; api() helper (worktrees.js:18, 36, 95, 121, 150) cannot name a machine; plugin not loaded on the gateway anyway (G-01). Also `live()` (worktrees.js:21) and the `remove` hook (:169) skip `s.machine`, so a graft's worktree is never offered for cleanup and "session running here" hints ignore it. `worktrees.json` (location template, absolute paths) is on the graft with no config route (hand-edited).
- Constraint: safety checks (`remove()` check then confirm with `seen` digest, running_in, issue_paths) must stay on the graft; two stateless calls survive a proxy.
- Fix: after G-01, drop the early return, pass machine through api(), thread `ctx.machine` through load/reshow/confirmRemoval, match `s.machine` to `ctx.machine` in `live()` and the remove hook. Add plugin config routes for `worktrees.json` (G-18). Peer sessions already group/tag by worktree correctly (`rewrite_summary`, `sessionGroup`; keep, add test).

### G-07 Worktrees leak into the graft's project picker (major; user example 2)

- One machine: page requests `/api/projects?main=1` when a step is registered, so linked worktrees whose main checkout is listed are hidden (grovyd.py:~600-609, `projects.main_of_worktree`); `trusted_projects()` includes worktrees (projects.py:138-156, esp. :145-146).
- Gateway: index.html:2724-2728 `const main = !machine && ext.steps.length ? 'main=1' : ''`; for a peer only `peer=NAME` is sent, so the graft returns every trusted folder including each worktree. `peers._get` forwards the query minus `peer`, so `main=1` would pass through. Picker shows basename+path only, no repo/worktree tags; first online machine chosen every time (WT-7); offline graft gives empty list plus error line (index.html:2730-2733).
- Fix: send `main=1` with `peer=` once the step works for grafts (shipping the leak fix alone hides worktrees with no way to reach them, so ship with G-06). Better: annotate each `/api/projects` entry (`main_of`/`repo`/`worktree`) so the page decides regardless of step state; older grafts ignore `main=1` (inferred), so also keep a client fallback. UX: remember last machine, show tags.

### G-08 GitHub inbox / PR listing absent from a gateway (major; user example 1)

- One machine: Alt+G / settings -> GitHub pull requests -> `GET /api/x/github/inbox` (no session; `plugins/github.py:676-678`; `project_repos()` over local projects, local `gh` login).
- Gateway: menu registered only `if (!grovy.trunkOnly)` (github.js:830-832). Per-session menu works via session-scoped routes (`current/pr/prs/diff/review_of`, POST `draft/review/merge/ready/ask/close/resolve`). On a mixed trunk the inbox covers only the hub's own machine. Documented as intended (DESIGN ~1899-1901).
- Fix: after G-01, page fans out `inbox` to each online machine (from `peers[]` in `/api/sessions`) with a short deadline, merges rows tagged by machine, shows per-machine errors, includes the local machine on a mixed trunk; drop the `trunkOnly` gate; put `{repo, machine}` in row context. Key rows by `(machine, repo, number)` (G-25: drafts/reviews are per machine, `plugins/github.py` `key(repo, n)` has no machine component).

### G-09 GitHub link clicks and `pluginOff` misdiagnosis (major)

- Clicking a github.com PR link calls `openPR({repo}, ...)` with no session (github.js:715), unlike the badge variant that passes `session` (:798). On a gateway it is not proxied, answers 404 "not found"; `call()` (github.js:78-87) sets `pluginOff = now+60s` on `/not found/` (and not `/no such|github:/`), which makes the badge (:804), `openRepo/openInbox` (:147/172), `openPR` (:327) and render hook (:706) inert for 60 s, breaking otherwise working proxied features. On a mixed trunk the click is answered by the hub's own `gh`, possibly the wrong machine.
- Root cause: link click not addressed to a machine; "plugin absent" inferred from an English substring; `pluginOff` is global not per machine (same pattern in git.js ~79-82, doc.js ~125, overleaf.js).
- Fix: add `session=grovy.session` when viewing a peer session, otherwise an explicit machine; return a structured error code for "plugin not loaded here" (distinct from route-level "not found") from `plugins.handle`; track `pluginOff` per machine.

### G-10 Plugin answers are proxied verbatim: session names come back unprefixed (major)

- GitHub: `sessions`, `closed_sessions`, `started` hold graft-local names (e.g. `review-foo-12`); `openSession(name)`, `call('close',{session:name})` (github.js:409-416) and `r.started` (:440) then point at nothing on the hub; `close` without prefix is not proxied and on a mixed trunk may act on a same-named local session. Rewind prefixes `name` itself page-side (rewind.js:32-40; sets `location.hash` immediately, possible race before the list catches up, GDR-6 inferred). Doc answers carry absolute `dir` of the graft. No shape/size check on plugin answers.
- Fix: routes declare which JSON keys hold session names and the proxy rewrites them centrally with `join(peer, name)` (and strips on the way in); minimum: page builds `pc:`-prefixed names from ctx. Generic JSON/size check in peers.py. Rewind: wait for session to appear or return prefixed name.

### G-11 Proxy timeout (20 s) below plugin route budgets (25-30 s) (major for git push / overleaf, minor otherwise)

- `REQUEST_TIMEOUT = 20` (peers.py:49, default in `Peer.open` :243) vs `ROUTE_TIMEOUT = 30` (plugins.py:29), `github.TIMEOUT=25`/`ROUTE_BUDGET=27` (github.py:50, 165), `git.PUSH_TIMEOUT=25` (git.py:40), `overleaf.NET_TIMEOUT=25` (overleaf.py:41). A 21-27 s operation shows 502 at the hub while completing on the graft; the user may retry and race it (merge, push, rewind fork create). Also affects `POST /api/sessions` create (SC-10, inferred frequency).
- Fix: for `PLUGIN` matches pass ~35 s through `_json`/`Peer.call`, keep 20 s for core API; avoid auto-retrying plugin POSTs; UI refreshes list before declaring create/fork failed. Test with a slow route behind the forwarder.

### G-12 `/btw` side question not proxied (minor)

`SESSION_POST` (peers.py:780) lacks `side`; gateway 403 (grovyd.py:866), mixed trunk falls to `core.valid_name("pc:x")` failure -> 404 (grovyd.py:873-876); page posts at index.html:~2128-2139. Fix: add `side` to `SESSION_POST`; test.

### G-13 Proxy coverage is duplicated regexes with no coverage test (minor)

Routing knowledge is split across grovyd.py (`do_GET`, `_route_post`, `TRUNK_*`), peers.py:773-783 and trunk constants; G-12 is the existing miss. Fix: one route table with scope tags (`session|id|machine|local|global`) consumed by dispatch, `Peers` and the gateway gate, plus a test that fails on unclassified routes (every route is proxied, refused, or listed as intentionally local).

### G-14 Model default/choices unavailable for grafts (minor)

New-session sheet calls `/api/model` only when `!machine` (index.html:2743-2747); a graft's picker offers just "Default"; Model command hidden on gateway (index.html:2468-2492 `modelCmd` returns null on `trunkOnly`); `/api/model` has no peer path (grovyd.py:598, 896). `manage.create` already accepts `model` (manage.py:80-81). Fix: proxy `/api/model` by `?peer=` (as `/api/projects`), show Model on the gateway with a machine picker. Scope: per machine. DESIGN:47 says peer sessions use the peer's default.

### G-15 Issues, new project, report: no peer path, extensions hidden (major)

- `/api/issues`, `/api/issues/projects`, `/api/issues/attachments`, `/api/projects/new|start|discard`, `/api/report*` are local-only and refused on a gateway (grovyd.py:816, 832, 847, gate; comments "Hub only"). `issues.js`, `projects.js`, `report.js` are in `TRUNK_HIDDEN`, although finish/rebase/discard and `GET /api/issues/<n>` are already proxied. Empty-state text says "On the computer, run claude once..." (index.html:~2771), unusable for a gateway user: a graft folder becomes trusted only by running claude there. Report on a graft returns 409 "grafted onto TRUNK: file grovy issues from the trunk itself for now" (`issues.py:443-455`, via `remote.trunk_host()`, a setup-record check so hand-wired grafts are not refused); a gateway-only user can never report a UI bug. `DESIGN.md:1988-1989, ~1394-1397` documents these as limits; NOTES-peers.md lists them as unfinished.
- Fix: route creation/uploads by machine (G-01 selector, extend `upload_target`, rewrite returned name to `pc:NAME` as `POST /api/sessions` does), un-hide the extensions with a machine picker (reuse new-session sheet), show the graft's projects dir, keep clone trust review on the graft, send abandon `discard` to the same machine; Report: pick a runner machine with grovy's repo trusted, decide refusal by daemon role. Help topics become capability-aware.

### G-16 No version/capability handshake; update invisible (major)

- `Peer.status()` has no version/plugins/role. Extensions guess from "not found" (github.js:81-86, 757-762; git.js; doc.js) and show "The GitHub plugin isn't loaded (restart grovy after updating)" (github.js:92-93) with no fix from the gateway. `rewrite_summary` rebuilds meta/issue/repo from fixed key lists, silently dropping a newer graft's fields (~668-672). `update` is hidden and `/api/update` canned; `/api/restart` restarts only the gateway; a graft restart sets sessions to unknown until the tunnel returns; update restarts `grovy-tunnel` (update.py:194).
- Fix: every daemon exposes read-only `GET /api/info` (or `/api/about`): `{version, api, role, plugins loaded/failed with built-in/user, extensions with on/off and needs, config schema, terminal on/off, tmux/claude present, update state, instructions.md present/hash}`. `Peer` fetches at connect and each resync and includes it in `peers[]` and `grovy peer ls`; page greys out unsupported machine-scoped features; absent = api 0. A stable machine id can ride along (G-21). Additive API rule for N releases. Update/restart by machine only through the explicit allowlisted channel, opt-in, with warning that sessions go unknown briefly.

### G-17 Notifications doubled or lost; push text assumes one machine (major)

- A graft's `Store._notify` fires its own notifier and plugins (store.py:228-239) and streams to `?notify=1` subscribers; the hub re-fires through its own notifier/push (trunk.py:35-45; peers.py:~408-452). If `GROVY_NOTIFY_CMD` is set on both, or push is enabled on a graft, one event notifies twice (inferred, not observed); throttle is hub-only; a graft's `PUBLIC_URL` link may be unreachable from the phone. After a link drop only waiting `input` is replayed (peers.py:550-551); `done`/`error` during the outage are lost (DESIGN ~1993-1998). Push works through a gateway (receives `pc:NAME` notifications) but `push.js:15` says "On the computer: grovy tls init", wrong for a gateway, and there is no per-machine mute.
- Fix: in graft mode do not run local notifier/push while a `?notify=1` subscriber is attached (or a per-machine setting, default off); optionally replay missed done/error via event cursor; fix push.js wording by `grovy.trunkOnly`; add test pushing a peer notification through `TrunkStore`. Scope: global on the trunk, per-machine only to mute.

### G-18 No declared config model: scope, schema, one store (major; user's overhaul, deferrable)

- Each feature invents storage and UI: idle (`data_dir()/config.json`, own sheet), model (`model.json`), worktrees (`worktrees.json`, no UI), push (VAPID/subscriptions in data_dir), github/doc/overleaf (env + gh/git credentials), theme/extensions (`appearance.py`), instructions.md (file), update/notify (env). `plugins.Api` offers only `data_dir()/config_dir()`. Env vars have no read-back API and no setup question (setup writes only HOME, STATE_DIR, BIND, PORT, TLS, TERMINAL into the unit, `install.service_unit`).
- Cost scales with number of extensions: each needs its own proxy and per-machine UI.
- Fix: see section 6.

### G-19 Remote configuration widens the trust boundary (constraint, major)

- Today the proxy allowlist is what stops a compromised gateway/phone from reaching `/api/restart` or `/api/extensions` on a graft; the graft token already opens the full API (and a shell if `GROVY_TERMINAL=on`). `GROVY_NOTIFY_CMD`, `GROVY_CLAUDE`, `plugins/*.py`, `instructions.md` (injected into SessionStart, claude.py:216-218), bind/TLS/auth, `GROVY_TERMINAL` are code-execution/prompt-injection vectors. `_setup_graft` defaults terminal consent to **Yes** (setupflow.py:~478-482, `rec.get("terminal", True)`). One token serves browser, tunnel and the trunk's whole API (grovyd.py:366-377, `/api/login-link`, `peers.json`); no rotation without re-adding the peer. SSH tunnel key can `-R` bind any Unix socket on the hub (permitlisten covers TCP only; DESIGN ~1847-1865).
- Rules for any config push: explicit `remote:true` key allowlist declared and validated on the graft, never pass-through; never remotely settable: `GROVY_TERMINAL`, bind/port/TLS/auth/token, `NOTIFY_CMD`, `CLAUDE`, plugins folder, `instructions.md`, `custom.*`, `HOME`/state dir (read-only display, change via local `grovy setup`); log pushes on the graft; state recorded where `cleanup.py` finds it (`cleanup.py:~119-147` knows key/units/marker only); add a DESIGN Trust bullet. Consider default terminal consent No or explicit in review step; graft mode refuses browser-only routes even with the token; later a separate trunk credential and `grovy peer rotate`.

### G-20 Offline/latency/clock semantics a single machine never has (major/minor)

- Dead-link detection up to `STREAM_TIMEOUT` 45 s plus ssh 30x3; sends then wait up to 20 s and return 502; nothing queued; page retries only dropped connections once with the same `X-Request-Id` (index.html:707-713), not 502; a timed-out request the graft did execute may be re-sent as a duplicate (inferred). Lists mark sessions unknown while detail is still tried (peers.py:558). Permission requests opened during an outage get only a "needs you" notification (peers.py:~550).
- Clock: `rewrite_detail` drops graft `now` (peers.py:718 "clocks assumed in sync"); page computes stall/"quiet for" as `serverNow() - last_event` (index.html:686-687, 1490, 1538, 1700), so a drifting graft shows false "stalled"; git.js `age()` likely too (inferred).
- Pages: `listed_pages()` has no state check and `_offline()` does not clear pages (peers.py:577-580, 454-463); opening one gives 502 or "This page was deleted." (peers.py:955-962), misreporting an unreachable graft; shared `/s/pc:TOKEN` stops while offline; share offers live in graft memory and vanish on graft restart (plugins.py:~102-116).
- Event amplification: each hint refetches the graft's full `/api/sessions` + `/api/pages` before publishing (peers.py:~500-540); `MAX_CONNECTIONS=64` contention unmeasured (inferred). Image proxy capped at `ANSWER_MAX=16 MB`, types png/jpeg/gif/webp (peers.py:51, 56).
- Fix: disable composer and show "X is offline" as soon as peers[] not online, fail sends fast; per-peer clock offset applied in rewrite_summary/event; mark graft pages with machine/state and distinguish 502 from 404; `?only=NAME` refresh; stream images with an explicit cap; document.

### G-21 Peer diagnostics and topology edge cases (major/minor)

- peers.json problems never reach the phone: `Peers.status()` returns `{"peers","problems"}` (peers.py:843-845) but `/api/sessions` sends only `["peers"]` (grovyd.py:589-592); `read_config` refuses the **whole** file if group/world-readable (peers.py:131-132) and drops bad entries (`check_entry` :103-116). On a gateway the user sees an empty list and "No machine is connected to this trunk yet" (index.html:2721). Fix: include `problems` in `/api/sessions` and render a warning line in the list and machine picker (CRIT-1, major).
- Duplicate entries (two names, same socket/token) become two Peers: every session twice, actions doubled (peers.py:805-833 keys by name; inferred). Fix: machine id in handshake, warn/refuse duplicates.
- Not transitive: a graft that is itself a mixed trunk has its `pc:` sessions dropped silently (`core.NAME_RE` has no `:`, `rewrite_summary` raises `Malformed`, `listed()` skips, peers.py:563-566, 599-600, 648-651). Fix: document single-level topology, optionally log/show "N sessions hidden".
- Trunk <-> gateway switch: marker file (setupflow.py:226-234) read once at start; as gateway, tmuxctl skips tmux (tmuxctl.py:33) and live Claude sessions keep running invisible (inferred). Fix: setup lists live grovy tmux sessions and confirms or refuses.

### G-22 Terminal/CLI parity (minor)

- `/screen`, `/terminal`, `/api/shell` have no peer regex; reachable only through CLI `grovy attach|shell|logs MACHINE:NAME` (`remote.py:20`, 122-134), requiring `GROVY_TERMINAL=on` on the graft (grovyd.py:957-966); the gateway UI cannot show whether it is on. Phone UI has no terminal for any machine.
- `remote.COMMANDS` = attach, logs, kill, resume, forget, rename, new. Limits (remote.py ~102-155; inferred line numbers): `resume --fresh` refused, `new` takes no claude args and needs an absolute path, rename cannot cross machines; `guide.md:179` does not mention them. Session tools (`page`, `x`, `image`, `note`, `show`, `progress`, `tail`) have no `MACHINE:` form and are in `LOCAL_ONLY` (cli.py:501-503), refused on a gateway for local names; inside a graft's session they work against the graft's own daemon.
- No CLI reads or changes another machine's config; `grovy peer ...` and `grovy shell` manage links only (inferred: no `grovy config`).
- `DESIGN.md:1990-1992` says "the hub's `grovy` command ... is local too": stale, contradicts remote.py and DESIGN ~1658-1676.
- Fix: add `grovy config [MACHINE:]get|set` over the same API as the settings UI (break-glass before G-03); optionally `grovy x MACHINE:PLUGIN` via G-01; fix the stale DESIGN text; show terminal consent read-only via `/api/info`.

### G-23 Hub plugin model across machines is undefined (minor)

Gateway loads only `push`; user plugins never run there; hub plugins' `grovy.on(event|state)`, `sessions()`, `session()`, `send()`, `start_session()`, `start_issue()`, `projects()` are local only (plugins.py:120-225, 263-286); peers reach plugins only through `notify`. Replaced built-ins or user plugins differ per graft with no UI hint (`doc.py`/`share.py` docstring: same name replaces). `custom.js` (gateway) and a user plugin (graft) can drift. Decision to document: plugins run on the machine with the repos/sessions; the gateway is routing + page only; Api calls stay local; cross-machine via addressed routes (G-01). Only add machine-aware Api reads if a plugin must orchestrate. List plugin names and built-in/user provenance in `/api/info` (G-16).

### G-24 Tests and docs do not cover parity (major/minor)

- Tests: `test_trunk.py:176-177` pins 404 for non-push plugins (`/api/x/git/status`, `/api/x/mine/hello`), which G-01 must change. `test_peers.py` has plugin-through-peer for rewind (`TestRewindThroughPeer`, ~439-514) and a 403/error path; no worktrees/github/git/doc/overleaf/idle/share through a peer or gateway (grep of test_peers for `worktree` empty; per auditor for the rest); `tests/test_github_badge.py:455` only asserts `session=a` for a peer session; no test of which extension scripts a trunk-only page inlines; gateway CLI not tested against a real graft; no parity fixture.
- Docs: `docs/customize.md:9-10` gives Idle steps that do not exist on a gateway; `README.md`/`guide.md` list Idle/Worktrees/Git/GitHub/Overleaf with no machine qualifier; `setup.md:77-78` defers to DESIGN.md; nothing says a graft serves its own phone UI; `examples/plugin.py`/customize.md do not say plugin state is per machine, a gateway loads only `push`, routes forward only with a session, events/Api are local; `DESIGN.md:1368-1370` ("Local sessions only") must change with G-06. Until parity lands add a short works / only-on-machine / not-on-gateway table to `setup.md`.

### G-25 Smaller items (minor/cosmetic)

| sub | item | note |
|---|---|---|
| a | GitHub errors say "this computer" (github.py:480-481, 505, 511) | machine unnamed on gateway; hub should prefix proxied plugin errors with machine name; never centralise credentials |
| b | GitHub drafts/reviews/prefs per machine, no machine in key | merged inbox must key by machine (inferred duplicates) |
| c | Git pane does not label machine; push errors carry graft credentials/paths (git.js, `doc.py` `dir=cwd`) | UI label only |
| d | Overleaf depends on `doc/list` and `grovy:open-doc`; works via proxy, version mismatch unnoticed | covered by G-16 |
| e | Cross-session message card shows sender's machine-local `from-name` (index.html:1151-1153) | page: prefix machine of the viewed session |
| f | Context-bar 5h/7d bubble has no machine label; grafts may use different accounts; `rewrite_summary` drops unknown meta keys | label by `summary.machine` |
| g | Setup never asks about extensions/prefs; `--role` accepts only trunk|graft while `ask_role` offers three (setupflow.py:119, 507); `grovy peer`/doctor point to graft UI | after G-02 offer a default profile on first connect |
| h | `~/.config/grovy/*` of a graft not inspectable (instructions.md, plugins/) | read-only inventory in `/api/info`; no remote write |
| i | Peer sessions group/tag by worktree correctly (WT-11) | keep, add regression test |

---

## 5. Requirements analysis

### 5.1 R-a: headless graft (no phone UI)

- What a graft must still serve: token-protected `/api/*` (peer protocol, plugin routes, config), `/api/events` SSE, `/p/<id>`, `/xfile/<id>`, `/s/<token>` (pre-login `/s/pc:` is proxied by the trunk, so the graft's `/s/` must remain), attachments/images, hook socket, terminal relay (if consented).
- What to refuse: `/`, assets, `manifest`, `sw.js`, login page/cookie, `/api/login-link`, theme, extension sheet, custom.* serving, push, update check, local notifier (unless no trunk subscribed).
- Mechanism: daemon-read role (marker + env), mirror of `trunk_only()`, written by setup (role graft) and removed by cleanup; `GROVY_GRAFT` or similar. Standalone one-machine trunk must stay unchanged (CLAUDE.md rule: without `peers.json` nothing may change).
- Prerequisites: G-01, G-02, G-16, break-glass CLI (G-22). Otherwise the graft becomes unconfigurable. Update `DESIGN.md:1745-1748`.
- Open: Unix socket listener instead of loopback TCP (G-03 note), keeping old grafts working (migrate on setup rerun).

### 5.2 R-b: remote configuration of grafts from the gateway

What config exists today and who can change it from a gateway:

| setting | stored | gateway can change graft's? |
|---|---|---|
| extension on/off | `extensions-on/off.json` in state dir | no |
| idle on/minutes | extension flag + `plugins/idle/config.json` | no (hidden) |
| default model | `model.json` | no |
| theme, custom.css/js, themes | state dir / config dir | gateway's own only (page-scoped) |
| worktree location template | `~/.config/grovy/worktrees.json` | no (hand-edited) |
| update check | env + per-daemon state | no |
| push subscriptions, VAPID | plugin data_dir | hub-only, n/a |
| env vars | systemd unit | no, by design |

Design: graft-side `GET/POST /api/config` returning a typed document (declared settings + read-only effective env + capabilities), proxied by the gateway by machine through an explicit allowlist; validation entirely on the graft. Security: section G-19. Compatibility: older graft answers 404 = unsupported, UI hides that machine's pane (needs G-16).

### 5.3 Feature parity matrix

Values: works / degraded / broken / n/a. "Gateway" means a trunk-only daemon with grafts. Mixed trunk differences in notes.

| feature | one-machine | gateway + grafts | notes |
|---|---|---|---|
| list/detail/history sessions | works | works | proxied; offline = unknown |
| prompts, interrupt, rename, restart, resume, kill, forget | works | works | 20 s timeout, no queue offline (G-20) |
| permissions allow/deny, AskUserQuestion, plan choose | works | works | skew risk (G-16) |
| attachments / images | works | degraded | images capped 16 MB (G-20) |
| new session in trusted folder | works | works | |
| new session model choice | works | degraded | only "Default" (G-14) |
| new project / trust bootstrap | works | broken | G-15 |
| new issue / finish issue | works | broken (new), degraded (finish proxied, ext hidden) | G-15 |
| report (Alt+R) | works | broken | G-15 |
| worktrees create/delete | works | broken | G-06 |
| worktrees leak into picker | n/a (hidden by main=1) | broken | G-07 |
| git pane (session scoped) | works | works | machine unlabeled; 20 s timeout on push (G-11) |
| doc notes (session scoped) | works | works | |
| overleaf | works | works | skew risk |
| rewind | works | works | name race (G-10) |
| share/xfile | works | works | offers lost on graft restart |
| GitHub per-session | works | works | unprefixed names (G-10), timeout (G-11) |
| GitHub PR inbox | works | broken | G-08 |
| GitHub link click | works | degraded (disables ext 60 s) | G-09 |
| idle | works | broken | G-05 |
| /btw side question | works | broken | G-12 |
| model setting | works | broken | G-14 |
| ⚙ Extensions | works | degraded (gateway's own only) | G-04 |
| ⚙ Theme / custom.css/js | works | works (page-scoped, gateway) | by design |
| update / version | works | broken | G-16 |
| notifications | works | degraded (dup/lost) | G-17 |
| push | works | works (hub only) | wording (G-17) |
| usage bubble | works | degraded | no machine label |
| CLI attach/logs/kill/... | works | works (needs terminal consent) | G-22 |
| CLI session tools (`x`, `page`, ...) | works | n/a on gateway | G-22 |
| graft headless | n/a | broken (R-a) | G-03 |
| graft configurable from gateway | n/a | broken (R-b) | G-02 |

---

## 6. Config model analysis

### 6.1 Inventory with proposed scope

Scope key: **G** global (gateway owns, pushed as default), **M** per machine (lives on the graft, edited through proxied API), **P** per project, **T** trunk/page-only (stays on the serving gateway), **L** local-only/never remote (env, CLI, local consent).

| setting | now | proposed scope | remotely settable |
|---|---|---|---|
| theme, custom.css/js, themes | state/config dir, page | T | n/a (gateway) |
| which extensions the page shows | `extensions-off/on.json` | T (page half) | gateway |
| daemon-side extension/plugin enablement | same file, read by plugins | M, with G default | yes |
| idle on/off, minutes | extension flag + plugin config | M with optional G default | yes |
| default model | `model.json` | M (graft's account/CLI) with optional G default | yes |
| worktree path template | `worktrees.json` | M, per-project override (P) | yes (paths validated on graft) |
| permission timeout/fallback (`PERMISSION_TIMEOUT*`), widgets, subagent hooks | env | M, optional G default; persist as settings | yes once persisted |
| update check opt-out | env | G default, M override | yes |
| notifier policy | env | G on trunk; M only to mute | mute only |
| push subscriptions, `PUSH_CONTACT` | plugin data / env | T | no |
| peers.json | trunk file | T | CLI only |
| `GROVY_TERMINAL` | env/unit | L (local consent) | **never** |
| `NOTIFY_CMD`, `CLAUDE`, `PROJECTS_DIR`, `PLUGINS`, `OOM_AVOID`, `DEBUG`, `UPDATE_REPO`, `PUBLIC_URL` | env | L | **never** (show read-only) |
| bind/port/TLS/auth/token/`HOSTS`/`STATE_DIR`/`HOME`/role | setup | L | **never** |
| instructions.md, plugins/*.py | config dir | M content, L write | **never** remotely; read-only inventory |
| trusted folders | `~/.claude.json` | M | only via explicit new-project flow |
| localStorage | browser | per browser | n/a |

(Classification is inferred by the auditors; the "can the gateway change it today" column was checked against `TRUNK_*` sets and index.html.)

### 6.2 Overhaul option space

| option | description | pros | cons |
|---|---|---|---|
| A. Do nothing structural, add per-machine proxy | G-01 + G-02 with hand-written routes per feature (idle, model, extensions) | fastest, solves examples | cost grows per extension; no scope declaration |
| B. Declared schema, no push | plugins/extensions declare `{key, type, default, bounds, label, scope}`; each daemon aggregates at `/api/config`; gateway renders one sheet per machine (machine switcher); values live on the daemon | one store/UI, additive API, validation on graft | no global defaults |
| C. B + global defaults pushed | gateway owns `scope:"global"` values and pushes defaults to grafts at connect; per-machine overrides stay on the graft | matches user's global vs per-machine vision | sync, conflict and offline-graft semantics; cleanup must know state |
| D. Pull model | graft pulls config from gateway | fewer open inbound paths | grafts only reach the trunk through tunnel; more moving parts |

Declaration surface (B/C), additive per CLAUDE.md "grow, don't change": `grovy.settings({key: {type, min, max, default, label, scope, help, remote}})` + `grovy.setting(key)` on the plugin `Api` (keep `/api/x/idle/config` as alias); extension manifest `{needs, scope, config}` on `grovy.extension`; extension declares `DEFAULT_OFF`; `window.grovy` gains a settings-sheet helper rendering from a schema for a given machine; registry module (e.g. `grovylib/settings.py`, name suggestion) with validators. `remote:false` keys are shown read-only.

**Recommendation: defer the declared-schema overhaul (B/C), but design for it now.** Phase the work so that a minimal per-machine channel (option A shaped as the future B transport) lands first: machine selector (G-01), `/api/info` (G-16), `/api/config` with per-machine values (G-02), starting with a hard-coded settings list (extensions on/off, idle, model, worktrees location) validated on the graft. Add scope tags and the manifest later without changing the API shape (value documents keyed by setting name). Global defaults pushed from the gateway (option C) are the last step and need an open decision (section 7.2).

---

## 7. Roadmap, open questions, test strategy

### 7.1 Suggested phasing (small independent steps)

| step | content | gaps | risk |
|---|---|---|---|
| 0 | quick fixes: `side` in `SESSION_POST`; plugin proxy timeout ~35 s; fix stale DESIGN text (`:1990-1992`); expose `problems` in `/api/sessions`; push.js wording; help topics trunk-aware | G-12, G-11, G-21, G-17, G-24 | low |
| 1 | machine selector for plugin routes (`peer=` on `/api/x/*`), `grovy.api` machine option, structured "plugin not loaded" error, per-machine `pluginOff`; update `test_trunk.py:176-177` | G-01, G-09 | medium: touches shared proxy; gate on `X-Grovy` |
| 2 | `/api/info` (version, plugins, extensions, terminal, role) on every daemon; Peer fetches, `peers[]` carries it, `grovy peer ls` shows it; UI gating | G-16 | low-medium |
| 3 | worktrees for grafts: remove bail-out, machine in api()/live()/remove hook, `main=1` with `peer=` (ship together) | G-06, G-07 | medium |
| 4 | GitHub: inbox fan-out, link-click addressing, session-name rewrite or page-side prefixing | G-08, G-09, G-10 | medium |
| 5 | `/api/config` on every daemon + proxy by machine with allowlist; per-machine settings sheet; un-hide idle with machine picker; model proxy | G-02, G-04, G-05, G-14 | medium-high (trust) |
| 6 | issues / new project / report by machine; un-hide extensions | G-15 | medium |
| 7 | notification policy in graft mode; break-glass `grovy config` | G-17, G-22 | medium |
| 8 | headless graft mode (marker/env, refuse UI routes, setup/cleanup/unit/docs, optional Unix socket) | G-03 | high: do last, escape hatch required |
| 9 | (deferred) declared settings schema, extension manifest, global defaults push | G-18, G-04 | design needed |
| ongoing | route table with scope tags + coverage test; docs; offline/clock polish | G-13, G-20, G-24 | low |

Dependencies: 1 before 3, 4, 5, 6; 2 before 5 (capability gating); 5 and 7 before 8.

### 7.2 Open questions for the user

1. Is the global-defaults-with-per-machine-override model wanted now, or per-machine values only for the first iteration?
2. Idle: per-machine only, or a global default plus override? Should a mixed trunk's own Idle UI list machines?
3. Terminal consent: should the graft setup default flip to No, and should the gateway ever be allowed to change it (recommended: never)?
4. Should the headless graft keep a local break-glass UI/CLI (`grovy config`) or ssh-only?
5. Graft listener: keep loopback TCP, or move to a Unix socket (breaks old grafts until setup is rerun)?
6. Should a graft's local notifier/push be off by default when it has a trunk?
7. Should the gateway allow update/restart of grafts, or only display version and skew?
8. Is transitive topology (graft behind graft) out of scope (recommended)?
9. Should the gateway ship the extensions currently in `TRUNK_HIDDEN` with a machine picker, or hide them per machine by capability?

### 7.3 Test strategy

- CLAUDE.md rules: stdlib only; no `shell=True`; DOM via `h()`; state changes under `Store` lock; every bug fix gets a regression test verified to **fail on old code** (`git worktree add /tmp/x HEAD`, copy new test file in); full suite `python3 -m unittest discover -s tests` before commit/restart; `GROVY_FAST=1` for the loop; keep `docs/DESIGN.md` (peers limitations ~1984-1998, trunk-only ~1867-1909, worktrees :1368-1370, graft :1745-1748, settings scope) and user guides (README one-liners, `guide.md`, `setup.md`, `customize.md`) in sync; run `python3 -c "import grovy; from grovylib import hook"` after editing hook-loaded modules; daemon changes need a restart only after tests pass; never touch the live daemon/port 7333; keep `examples/grovy.service`, setup/cleanup in step.
- Parity fixture: parametrized test body run against a local `Store` and against gateway + real-plugin peer daemon (extend the real-peer fixture used by `TestRewindThroughPeer`, test_peers.py ~480-514, to load doc/git/overleaf/share/worktrees/github with fake `gh`). Cover: worktrees list/create/remove (check then confirm + `seen`, refusal while a session runs) and `main=1` project list through the peer; GitHub inbox fan-out and session rewrite; idle config get/set via machine selector; `/api/config` allowlist rejects non-`remote` keys; old graft returns 404 -> UI treats as unsupported.
- Route coverage test (G-13): every route is proxied, refused, or explicitly local.
- Trunk-only page test: assert which extension scripts a `GROVY_TRUNK_ONLY` page inlines (`test_trunk.py`); update the pinned 404s at test_trunk.py:176-177.
- Slow-route test behind the forwarder for G-11. Frontend tests in `tests/test_frontend.py`/`test_github_badge.py` (node) for `ctx.machine` paths, `pluginOff` per machine.
- Headless graft: `test_http.py`/`test_peers.py` assert UI routes refused, API/SSE/`/p`/`/xfile`/`/s` served, token still required, cleanup removes marker; standalone trunk unchanged.
- UI checks per CLAUDE.md: `node --check` on the extracted script; headless firefox screenshots with stubbed `fetch`/`EventSource`.

---

## 8. Appendix: caveats (inferred, not verified)

- Nothing was executed. All findings come from reading code on HEAD c48811f; line numbers were spot-checked but may be off by a few lines.
- Not re-read by the auditors (taken from other auditors' notes): `graft.py` internals beyond its header/probe, `remote.py` limit lines (~102-155), `cli.py` build_parser for a `config` command (absence inferred), `context-bar.js`, `uploads.py` limits, `DESIGN.md` lines ~1394-1397, ~1658-1676, ~1702-1706 and parts of 1993-1998, `rewrite_summary` meta whitelist lines (~668-672), `store.py:209,216` emit points, `git.js age()` clock use, `doc.js`/`overleaf.js` `pluginOff` handling.
- Inferred behaviours: that a mixed trunk answers session-less plugin routes with its own plugin against the hub's filesystem; double notifications (needs both daemons to have a notifier/push configured); push on a graft being useless (loopback is a secure context, but the phone cannot reach it); duplicate-socket peers listing sessions twice; stranded tmux sessions after trunk -> gateway; older grafts ignoring `main=1`; kill via `/api/sessions/<n>/kill` routing through the `pc:` prefix for worktree cleanup (not traced); extension error swallowing in the UI for 404s; `MAX_CONNECTIONS=64` contention; duplicate request on 502 retry; whether hidden extensions are listed in the gateway's Extensions sheet (believed not); `trusted_projects()` older-graft behaviour.
- Corrections applied during verification: plugin-proxy lines are peers.py:979-986 (GET) and 1061-1065 (POST); the claim that github.js misreports "plugin not loaded" is mostly hypothetical for session-scoped calls but real for link clicks (G-09); `role` inference line is setupflow.py:69; `ask_role` offers three roles while `--role` accepts two (gateway is `--trunk-only`).
- Severities are the auditors' judgement and the ranking in 3.2 is a synthesis.
