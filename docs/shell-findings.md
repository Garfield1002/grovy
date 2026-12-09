# Shell stress test: findings

Gaps, awkwardness and bugs in grovy's v2 primitives that building the shell exposed (`grovy twig` REPL, the
`files` plugin, then every phase's utilities). Each says what was hit, where, and what was done: **fixed** (in grovy, on this branch), **worked
around** (in the shell or plugin, with the cost named), or **open** (a decision for the user).

## Summary

Status: **fixed** (in grovy), **worked around** (cost named below), **open** (a gap, no decision needed yet),
**decide** (needs the user), **noted** (decided or documented, nothing to do). `P3.12` = phase 3, item 12 below.

| # | finding | status | where |
|---|---|---|---|
| P1.1 | a held (ask) call couldn't say it was held | fixed | socket `progress`, `cmdclient.call(on_ask=)` |
| P1.2 | plugins couldn't filter with twig | fixed | `grovy.fn`, `grovy.where` |
| P1.3 | twig can't name REPL history (`$1`) | worked around | `repl.rewrite_refs` |
| P1.4 | no public free-variable query on a core | worked around | `twig._free_in` |
| P1.5 | a watch's map/filter has no env | worked around | `repl.literal_core` |
| P1.6 | a plugin can't tell whether a key is watched | fixed | `grovy.watched` |
| P1.7 | a read command can't make a handle (`files.get` not watchable) | open | `files.get` |
| P1.8 | every `files.get` leaves a stream (no writer) | open (bit P7.3) | `files.get`, `objects.py` |
| P1.9 | no "who am I" | open | — |
| P1.10 | schemas carry no display hints (time, bytes) | fixed (UA.4) | schema `format`, `render.py` |
| P1.11 | lists have no paging convention | open | `files.list` |

| P1.10 | schemas carry no display hints (time, bytes) | open | `cmdcli`/`repl` renderers |
| P1.11 | lists have no paging convention | fixed for files (ux-b): `limit`/`after` (a name) on files.list, `{items, next}` with a path cursor on files.find; no general convention yet | `files.list`, `files.find` |
| P1.12 | no error code for "the OS refused"; `stream.new {path}` says not_found for EACCES | decide | `objects.py` |
| P1.13 | twig has no bitwise ops / time formatting | noted | twig |
| P1.14 | `grovy:path` can't name a link | fixed (P3.1) | `grovy:entry` |
| P1.15 | forwarded calls carry no cwd | noted | `peercmds` |
| P1.16 | no path completion from the daemon | worked around | `repl._paths` |
| P1.17 | `cmdclient.watch` always uses the shared socket | open | `cmdclient.watch` |
| P1.18 | Callables carry no machine | decide (P4.6) | Callables, `run` |
| P1.19 | the REPL's command list is cached | worked around | `repl.commands` |
| P1.20 | an ask grant on a handle-making command refuses | open | `registry` handles |
| P1.21 | a caller-independent watch could show what watchers may not see | fixed | `objects._recompute` |
| P1.22 | REPL robustness (errors, Ctrl-C, quoting, escapes) | fixed | `repl.py` |
| P2.1 | no command makes a notification | fixed (confirm) | `notification.new` |
| P2.2 | no schema form for `Known<T>` | decide | schema subset |
| P2.3 | core `returns` schemas never validated | worked around | tests |
| P2.4 | no "is this key watched" in core | fixed | `Objects.watched` |
| P2.5 | `volatile` is top-level only | worked around | `machine.list` |
| P2.6 | `machine` can't be an argument | open | registry |
| P2.7 | a peer's version is unknown to the hub | open | peer hello |
| P2.8 | a graft can't see its trunk | noted | peers |
| P2.9 | no canonical machine identity | open | `machine.get` |
| P2.10 | a peer's state change invalidates everything | open | `peers` |
| P2.11 | offline at subscription vs later look different to a rule | open | watches, rules |
| P2.12 | twig `any` over Unknowns | noted | guide |
| P2.13 | a program can't read what its own rule notified | open | `notification.list` |
| P2.14 | a call could hide a change from a watch | fixed | machine sampler |
| P2.15 | notifications of no session | fixed | push, peers |
| P2.16 | mount points aren't text | fixed | `machine` |
| P2.17 | notification text was free-form | fixed | `notification.new` |
| P3.1 | no path type naming a link itself | fixed (confirm) | `grovy:entry` |
| P3.2 | an ask's OK named the path, not the file | fixed for entry; decide for `grovy:path` | `corecmds` |
| P3.3 | a destructive REPL line ran without asking | fixed | `repl` |
| P3.4 | a plugin command goes on after its caller gave up | fixed for files; open in general | `plugins` |
| P3.5 | a handle isn't accepted where its id is | fixed in the frontends (UA.2) | `cmdcli.handle_id` |
| P3.6 | a plugin reads a stream only through the dispatcher | worked around | `files._pump` |
| P3.7 | no one convention for "only if absent" | decide | files, transfer, `if_version` |
| P3.8 | errors can't be acted on in the REPL | open | `repl` |
| P3.9 | `destructive` is per command, not per argument | worked around | `repl` |
| P3.10 | move/copy aren't verbs | noted | registry |
| P3.11 | should `files.remove` by others ask by default? | decide | `grants.DEFAULTS` |
| P3.12 | a peer stream as `from` writes on the peer | decide | `peercmds.route`, routing-proposal.md |
| P3.13 | recursive remove crossed a bind mount | fixed | `files.remove` |
| P3.14 | "a read command" once for a known command | fixed (message) | `repl.find_command` |
| P3.15 | grants inside a folder bypassed via the folder | fixed | `grovy:tree`, `grovy.authorize` |
| P3.16 | a deep tree exhausted descriptors | fixed | `files._rmtree` |
| P3.17 | a replacing write was readable meanwhile | fixed | `files._new_file` |
| P3.18 | `files remove ..` | fixed | `grovy:entry` |
| P3.19 | cross-device rename of a link offered to copy its target | fixed | `files.rename` |
| P3.20 | temporaries left by a crash | fixed | `files._clean_stale` |
| P4.1 | a promise could only be followed | fixed | `promise.get` |
| P4.2 | a plugin's objects were always its own | fixed | `Api.cell/stream/promise(caller=)` |
| P4.3 | no stable "who" for plugins | fixed (two implementations) | `grovy.principal`, `rules._ident` |
| P4.5 | plugins can't declare a default ask | fixed in P5.1 | `other_session` |
| P4.6 | Callables from another machine name no machine | decide | `rewrite_result`, `run`, rules |
| P4.7 | the hub's grants can't see a forwarded call's paths | decide | `peercmds.ROUTED` |
| P4.8 | grants checked when a job starts only | fixed (P6.2); transfers could adopt | `grovy.authorized` |
| P4.9 | a rejected promise carries no data | open | `promise_settle` |
| P4.10 | no unload hook for a plugin's threads | partly fixed (P6.4) | `ctx.cancelled()` |
| P4.11 | `data_dir()` is the process's, not the Store's | open | `plugins` |
| P4.12 | `Known<T>` isn't a schema type | decide (= P2.2) | schema subset |
| P4.13–14 | rules → notification works; copy has no verb | noted | |
| P4.15 | a forwarded session's identity is its name | decide | peer protocol |
| P4.16 | settling re-checked the origin | fixed | `objects` `check=False` |
| P4.17 | no byte-safe path in JSON | decide | every path-returning command |
| P5.1 | a plugin couldn't declare a default ask | fixed (confirm name) | `other_session` |
| P5.2 | a plugin type couldn't name its session | fixed | `grovy.type(in_session=)` |
| P5.3 | a plugin type can't route by machine | decide | DESIGN "Known limitations" |
| P5.4–5 | watched; pane pids for plugins | fixed | `grovy.watched`, `grovy.panes` |
| P5.6 | sampler bugs aren't shared | open | machine, taskmgr |
| P5.7 | the CLI prints an Unknown raw in tables | fixed (UA.4) | `render.py` |
| P5.8 | `where` on a Known field needs `??` | noted | error message |
| P5.9–10 | consent identity for plugin types; no process start | noted | |
| P5.11 | forwarded callers skipped `ask_sessions` | fixed | `peercmds.forward` |
| P5.12 | scratch tmux lands on the user's server while `$TMUX` is set | open | CLAUDE.md recipe |
| P5.13 | read commands leak by default | fixed for taskmgr; decide (private fields) | `grovy.mine` |
| P5.14 | smaller review fixes | fixed | taskmgr |
| P6.1–5 | job progress lost; authority at start; job prefixes; unload; plugin `user_only_args` | fixed | `jobs.py`, `plugins.py` |
| P6.6 | `user_only_args` is presence-based | decide | registry |
| P6.7 | a plugin can't hand a live object to its job | fixed (httpclient): `jobs.new(context=)`; the server's hand-over table stays | `jobs.py` |
| P6.8 | "port" isn't a resource | worked around | — |
| P6.9 | a server's record is persisted though it can't survive | worked around | `jobs.json` |
| P6.10 | HTTP client: authority (`grovy:url`, default) | done (httpclient): `http:url` + `grovy:address`, non-public closed by default | `plugins/_http_client.py`, `grants.restricted` |
| P6.11 | symlinks inside a served root are refused | open | `http` |
| P6.12 | served pages are same-site with grovy | noted | DESIGN |
| P6.13 | no "ask before" for a command that leaves authority running | decide | grants |
| P6.14–21 | review fixes (capability URL, rebinding, caps, ...) | fixed | `plugins/http.py` |
| P7.1 | a rule on a machine didn't bind a call routed there by a handle | fixed | `peercmds.route` |
| P7.2 | a forwarded call over 256 KB fails as "sent, no answer: it may have run" | open (patch handed to the twig agent: peercmds is theirs now) | `peercmds._send`, `grovyd.MAX_BODY` |
| P7.3 | `files.get`'s content can't be removed: a tree copy would hit the 500-stream cap | worked around | `xcopy` uses `stream.new {path}` |
| P7.4 | `files.new` makes no links, sets no mode/mtime | worked around (said) | `xcopy` |
| P7.5 | a relayed file must land within `files.new`'s 30 s | open | `plugins.ROUTE_TIMEOUT` |
| P7.6 | the cross-machine copy isn't a job | decide (= P3.12) | routing-proposal.md |
| P7.7 | a transfer's conflict rejects as `failed` | fixed (ux-b): `JobFailed(code=)` | `jobs.py`, `transfer` |
| P7.8 | no name for "this machine" in `pc:/path` | open (= P2.9) | `xcopy.place` |
| UA.1 | CLI/REPL rough edges from the hands-on review (pipes, quoting, help, errors) | fixed | `cmdcli`, `repl`, `cli` |
| UA.2 | a handle is data, its id is what commands take | fixed in the frontends; open in the registry | `cmdcli.handle_id` |
| UA.3 | `grovy help NOUN` only knows commands | fixed (topics `twig`, `watch`; older subcommands) | `helptopics` |
| UA.4 | three renderers, raw epochs/bytes, alphabetical columns, `watch` printing JSON | fixed (order: partly) | `render.py`, schema `format` |
| UA.5 | twig has no clock; `now` is the frontend's | fixed (a frontend name) | `repl.env_for`, `cmdcli.with_now` |
| UA.6 | a new built-in on an older daemon or peer is "unknown function" | open | twig `VERSION` |
| UA.7 | `_ => _` refused for no reason | fixed | twig parser, `to_text` |
| UA.8 | a twig in a long-lived watch/rule keeps the `now` it was sent with | noted | DESIGN |
| UA.9 | bash completion knew no options, enum values or ids | fixed (asks grovyd, bounded) | `completion.command_candidates` |

| UXB.1 | durability was one fsync per file, in turn (20k files 25 s) | fixed: batched, concurrent fsyncs before placing | `transfer` |
| UXB.2 | a name that isn't UTF-8 failed a whole listing; such an entry can't be named back in any command, and its shown `path` can be another file's real name | fixed (shown escaped + `raw_path`; files.find's cursor is the real path, `b64:` when not UTF-8); naming it: open (a `grovy:path` raw form would touch every path-taking command) | `files`, every `grovy:path` |
| UXB.3 | result schemas are checked item by item: half of a 10,000-entry page's cost | open | `plugins._answer`, `schema.validate` |
| UXB.4 | a job's failure had one code (`failed`) | fixed: `JobFailed(code=)` | `jobs.py` |
| UXB.5 | scripts couldn't wait for a job | fixed: `call(wait=)`, `--wait` (client only) | `cmdclient`, `cmdcli` |
| UXB.6 | a grant names one command: `deny files.list(X/**)` doesn't cover `files.find` | noted (`files.*`) | grants |
| UXB.8 | `find` added to `registry.VERBS` (files.find; a list paged with a cursor isn't `list`'s shape) | decide (or rename to `files.tree.list`) | `registry.VERBS` |
| UXB.7 | fixed dead bands were noise on a big machine | fixed: steps scale with the total | `machine.get` |

## Decisions for the user

1. **Cross-machine routing** (P3.12, P7.6): the v2 rule "a stream argument from another machine is read here", an
   explicit `stream.relay`, or keep the frontend pump. See `docs/routing-proposal.md`.
2. **Location in data** (P1.18, P4.6, P4.7, P5.3): Callables carrying `machine`; a `MACHINE:/path` form for hub-side
   path grants; `routed=True` plugin types.
3. **Confirm new core pieces**: `notification.new` and its caps (P2.1), `grovy:entry` (P3.1), `grovy:tree`
   (P3.15), the `other_session` option's name (P5.1).
4. **Default asks**: `files.remove` by a caller other than you (P3.11); lasting consent for calls that leave
   authority running, and a plugin-declarable "ask others" (P6.13); `user_only_args` with allowed values (P6.6).
5. **Consent binding for `grovy:path`** (P3.2): bind an OK to the file's identity, as `grovy:entry` does.
6. **Schema additions**: a `Known<T>` keyword (P2.2/P4.12), display hints (P1.10), private fields the dispatcher
   masks (P5.13), one byte-safe path convention (P4.17).
7. **One conflict convention** (P3.7): `if_absent`, `on_conflict`, `if_version`.
8. **Content handles** (P1.7, P1.8, P1.20): lazy or writer-less handles for `files.get`.
9. **Error codes** (P1.12): `stream.new {path}` mapping EACCES to `not_found` (changes an existing command).
10. **Peer protocol**: a forwarded session's stable id (P4.15), a version in the hello (P2.7), a size check on the
    hub before forwarding (P7.2).
11. **HTTP client** (P6.10): built (branch httpclient). Confirm: `grovy:address` and the rule that the built-in allow-all doesn't cover a non-public address (HC.1), `local` counted with you (HC.2).

## Phase 1 (REPL, files.list / files.get)

### Fixed in grovy

1. **A held call couldn't say it was held.** A command a grant makes `ask` blocks the socket call silently until
   the phone answers; a terminal can't tell "waiting on your phone" from "slow" (`grovyd.py` `_cmd`,
   `grovylib/registry.py` `_clear`). Fixed by growing the socket protocol, opt-in: a `cmd` message with
   `"progress": true` may get `{"asking": {id, command, why, note}}` lines before its answer (`Caller.on_ask`, called
   once the ask is open; nothing written after the answer). `cmdclient.call(..., on_ask=)`; `client.sock_request`
   takes `interim=`. Older clients never see it. A watch has no such need (it never asks).
2. **A plugin couldn't filter with twig without importing grovylib.** `where`/`sort_by` on core lists use
   `fns.apply_list` (`grovylib/fns.py`), which isn't in the plugin Api, and the budget key needs the caller. Added
   `grovy.fn(input=, doc=)` (the argument schema) and `grovy.where(call, items, label=)` (`grovylib/plugins.py`).

### Worked around (cost named)

3. **twig can't name REPL history.** `$1` doesn't lex (`twig.py:307` `_ident_start`), and `_` is the placeholder,
   not "the last value". The REPL rewrites `$N` → `__N` outside quotes and maps names back in messages; `_` = last
   works only because a top-level `_` function is applied to the last result. A `_` nested inside a built-in's
   function argument is that argument, not the last result (`$N` is needed there). Fine for a frontend; a twig-level
   notion of "host-provided names" (e.g. a reserved `$` sigil in the grammar) would remove the rewrite.
4. **No public free-variable query on a core.** The REPL passes only the names a line uses (decoding all history as
   env would be costly), via the private `twig._free_in` (`twig.py:2424`). Suggest a public `twig.free_names(core)`.
5. **A watch's map/filter has no env.** The socket `watch` takes `map`/`filter` cores but no environment
   (`grovylib/watches.py` `subscribe`, `cmdclient.watch`), and `where` arguments likewise. The REPL inlines each REPL
   name the twig uses as `let NAME = <literal>; …` around the core. Cost: values travel inside the core, capped by
   `fns.CORE_MAX` (256 KB, `fns.py:23`), and are re-checked as code. Suggest an `env` beside `map`/`filter` (and a
   function argument form `{core, env}`), checked against size like input.
6. **A plugin can't tell whether a key is watched.** *Fixed after review:* `grovy.watched(key)` in the plugin Api
   (over `Objects.watched`, from shell-p2); the files poller follows only watched folders (never evicting one, and
   following a missing one so its return is noticed) instead of probing with invalidations.
7. **A read command can't make a handle.** `files.get` returns the stat *and* the content's stream; a stream made
   per recompute would change the result's hash every time (and fill the caller's stream quota), so `files.get` is
   `handles=True`, not `read`, and not watchable. Watching one file means `files.list PARENT` with a `where` on the
   name. Suggest either a lazy content handle (a `Ref` resolved to a stream on first read) or splitting stat (read)
   from content (`stream.new {path}`).
8. **Every `files.get` leaves a stream behind.** Its content is `stream.new {path, ttl: 3600}` on the caller's
   authority (so revocation works), but the writer — the only way for a non-user to remove it early — is dropped by
   the plugin; each one counts against the caller's 500 streams (`objects.py:51` `STREAMS_PER_CALLER`) for an hour.
   A loop of `files get` can hit the cap. Suggest a writer-less "ephemeral" path stream, or handing the writer back.
9. **No "who am I".** The REPL banner says `local` or `session $GROVY_SESSION`, which is what the client *claims*;
   the daemon decides (pane ancestry, socket). Suggest a `grovy.caller.get` (or `session.get self` for `local` too).
10. **Schemas carry no display hints.** `mtime` is a number; the CLI table prints `1796776720.084`
    (`cmdcli.py:167` `render`), the REPL formats columns named `mtime/updated/created/…` as local time by name. A
    schema `format` (time, bytes, duration) would let every frontend format alike. (Two renderers now exist: cmdcli's
    and repl's; they should merge once that hint exists.)
11. **Lists have no paging convention.** A huge folder is refused past 10,000 entries (after `where`) with `failed`,
    never cut silently; there's no `{items, next}` shape or `from`/`max` convention for list commands outside
    `notification.list`/`stream.get`.
12. **No error code for "the OS refused".** `denied` means grants; an EACCES from the file system is `failed` with
    `data.errno` in `files.*`. Meanwhile path-backed `stream.new` maps *every* OSError (EACCES, ELOOP, EIO) to
    `not_found` (`objects.py:1014`): a permission problem reads as "doesn't exist" — a guess. Should be `failed`
    with errno, as files does (left for a review: it changes an existing command's error).
13. **`twig` has no bitwise operators**, so `mode` is an octal string (`"0644"`) rather than an integer (usable with
    `starts_with`, `==`), and no time formatting built-ins (time is an argument, by design).

### Open (decisions)

14. **`grovy:path` always follows symlinks** (`corecmds.py:113` `_resolve_path` = realpath). Good for grants, but a
    command can never address a link itself: `files.get LINK` describes the target, and a future `files.remove
    LINK` (phase 3) would remove the *target*. Phase 3 needs a "the path's parent canonical, its last component as
    given" resolution (lstat semantics), with grants matching the canonical parent + name.
15. **Forwarded calls carry no cwd.** `peercmds.caller_from_header` (`peercmds.py:70`) builds the peer's caller
    without a cwd, so `@pc files list .` is `invalid` ("an absolute path") on the peer while `~` works (the peer's
    home). Arguably right (the hub's cwd means nothing there); the REPL could say so earlier.
16. **`grovy:path` has no completion, and completion is withheld from non-users for all but sessions and pages**
    (`corecmds.py:409`, DESIGN "Commands"). The REPL completes paths from the terminal's own file system, which is
    right locally and impossible for `@pc` (no completion there).
17. **`cmdclient.watch` always uses the shared socket** (`cmdclient.py:143` `core.sock_path()`), unlike `call`
    (`client_sock_path`: the session's own). Inside a pane it still works (pane ancestry), but in a container that
    mounts only the session's socket (tups), `grovy watch` and the REPL's `watch` would fail.
18. **Callables carry no machine.** `run` of `[{cmd, args}]` from `@pc` runs them all there; a list can't mix
    machines except by `pc:` prefixes on session/page/prompt arguments. A command with a `grovy:path` argument
    can't be routed by its argument (paths have no `pc:` form).
19. **The REPL's command list is cached** per machine; an unknown `NOUN VERB` asks again (at most every 5 s), so a
    plugin loaded since is found. Watching `command.list` (key `command`) would be the reactive form.
20. **An `ask` grant on a command that makes a handle refuses instead of asking** (`registry.py` `call`, the
    `handles` branch: the handle's origin is re-checked on every use and an OK covers one call). So
    `{"ask": ["files.get"]}` makes `files get` simply `denied` ("needs a grant that allows it"), while
    `{"ask": ["files.list"]}` asks on the phone. Consistent with the design, surprising at the prompt: a user who
    wants "ask before reading my files" can't express it for content. Lazy content handles (7) would remove this.

### From the adversarial review of phase 1

21. **A caller-independent watch could show what its watchers were never allowed to see** (core, `objects.py`
    `_recompute`): it recomputes as `grovy` and resolves its arguments again (a `grovy:path` realpath), while each
    watcher had been authorized on the first call's resources. Swap a watched folder for a symlink to a denied one,
    and the watch delivered the denied folder's entries. *Fixed generally:* a recompute whose resources differ from
    the watch's first ones reads `conflict` (until they name the same again), for every read command. And
    `files.list` lists from one descriptor checked to be the canonical path (`/proc/self/fd`), so the one-off
    call's resolve-then-open race is a `conflict` too. The lesson for v2: *resolved* resources are part of what a
    watch's authorization covers; anything re-resolved later must be compared, not trusted.
22. **REPL robustness** (fixed): error values of any shape (`{"$err": "x"}`, escape sequences in code/message) are
    printed safely and can't crash the shell; Ctrl-C ends a `grovy twig -` script (130) instead of running the next
    line; a default `--machine` no longer breaks twig lines; quoted words are never expanded and an expanded `$x`
    can never become an option; a destructive `run` shows its arguments whole; `follow` on a terminal shows
    control characters instead of obeying them.

## Phase 2: machine.list / machine.get

1. **No command makes a notification.** Rules are "effects as data", and the design's own example notifies
   (`push.notify.bind(...)`), but no such command existed: a rule could not tell you anything. *Done:* core
   `notification.new {text, kind: done|error}` → `Store._notify` (so phone, push, notifier and `notification.list`
   all get it). Attributed (a session's under its name; anyone else's prefixed with who sent it; "needs you" stays
   grovy's), capped at 10 a minute per caller other than you. *To confirm:* it is a new core command on an existing
   noun, not a new primitive; the cap and the `input` exclusion are choices to review.
2. **No schema form for `Known<T>`.** The subset's only union is a tagged `oneOf`, and `{"$unknown": {...}}` has no
   discriminator, so `Known<int>` can't be written exactly. *Done:* `{"type": ["integer", "object"]}` (and the same
   for arrays): loose (any object passes for "unknown"), and a `Known<record>` can't be told from the record, so
   `memory` is a record of Known fields rather than a Known record. twig's checker accepts these and `??`/`match`
   work at run time. *Proposal:* a schema keyword (`"known": SCHEMA`) both the validator and twig's checker
   understand.
3. **Core `returns` schemas are never validated.** commands.md says core results are checked "in tests and dev
   mode"; nothing does (`registry.call` ignores `returns`), and no core command declared one before `machine.*`.
   *Done:* the tests validate machine.* results against their schemas explicitly. *Proposal:* validate in
   `registry.call` under a test/dev flag.
4. **No way to ask whether anyone watches a key.** A sampler should only sample while watched. *Done:*
   `Objects.watched(key)` (four lines over `by_dep`). A hub's remote watch counts on the peer (it is a derived watch
   there), so a peer samples only while some hub watches it.
5. **`volatile` is top-level only.** `machine.list`'s per-peer `last_seen` moves on every ping and can't be marked
   volatile inside a list. *Done:* rounded down to the minute. *Proposal:* volatile paths (`*.last_seen`).
6. **`machine` can't be an argument.** It is reserved beside the arguments (so no schema collides), so
   `machine.get {machine?}` isn't expressible: it is `machine.get` with `--machine pc` / `machine=`. Fine, but
   `grovy machine get pc` (positional) doesn't work, and a shell will want it.
7. **A peer's version is unknown to the hub.** `Peer.status` has no version and the event stream's hello doesn't
   carry one. `machine.list` says unknown for peers (with how to ask). *Proposal:* the hello carries `version`.
8. **A graft can't see its trunk.** The link is one way (hub → peer), so on a graft `machine.list` lists only itself.
   Documented, not papered over.
9. **No canonical machine identity.** `machine.get` names a machine by its host name; a hub names the same machine
   by its peers.json key (`pc`). The result of `machine.get --machine pc` says `name: "sashimi"`. Location
   transparency would want one name, or both (`name` and the caller's `machine`).
10. **Peer state changes invalidate everything.** `Peer` publishes `None` ("anything changed": `invalidate("*")`), so
    every derived watch recomputes when a link flaps; there is no `peers` key. `machine.list` declares `peers`
    anyway (nothing touches it; `*` does the work).
11. **Offline at subscription vs offline later.** A watch on another machine that is already offline is refused
    (`unavailable`): a rule over it logs an error and retries every 30 s, and its function never runs. If the link
    drops *after* it started, the function gets an `Err` value it can `match` (tested). The two should look the
    same to a rule (an Err part in both cases).
12. **twig `any` over Unknowns**: `[true, Unknown].any(...)` is `true` and `[false, Unknown]` is Unknown (CEL's
    rule). Right, but worth a line in the guide when people write disk rules over mounts whose size can't be read.
13. **A program can't read what its own rule said.** `notification.list` gives a caller outside any session (your
    terminal, `local`) other callers' records without their text, and a `local` caller's own are "other": the
    terminal that made a disk rule sees that a notification came, not what it said (only the phone does). Found with
    the guide's example on a scratch daemon; left as is (it is the limited view `session.get` also gives).

### From the adversarial review of phase 2 (fixed)

14. **A call could hide a change from a watch.** The sampler compared with the last value, which a `machine.get`
    between two rounds had replaced without invalidating: whoever measures now invalidates. Generalises: a cached
    read command shared by calls and a sampler must invalidate from every path that refreshes the cache.
15. **Notifications of no session** reached push as `session: null` (the phone said "null failed"), and the hub
    dropped a peer's session-less notification. Both fixed (`""`, `grovy` in the title, relayed as `pc: …`).
    Notification records have no notion of "this machine" or "a rule": the sender lives in the text.
16. **Mount points aren't text.** `/proc/self/mounts` is bytes; read as ASCII, a UTF-8 mount point was garbled and its
    size unknown. Fixed (bytes in, U+FFFD only for display), and statvfs runs with a timeout, outside the lock.
17. **Notification text was free-form**: a new line or bidi control could fake another line in the notifier or push.
    Now one line, stripped, always prefixed with the sender. A structured `from` field the UI renders would be
    better than a text prefix.

## Phase 3: files.new / files.rename / files.remove

### Fixed in grovy

1. **No path type could name a link itself** (phase 1 finding 14). *Done (core):* a sibling domain type
   `grovy:entry` (`corecmds._resolve_entry`): `~`, relative to the CLI's cwd, trailing slashes dropped, the folder
   realpath'ed and the last part kept as given (`.`/`..` name folders: canonical whole). Grants match that value, so
   a rule on a link's target never covers the link. `grovy:path` is unchanged. A new core domain type on an existing
   mechanism, not a new primitive: *to confirm*.
2. **An ask's OK on a path named the path, not the file.** `grovy:path` has no `version_key`/`ident`, so an OK to act
   on `/x` carried over to whatever `/x` was by then. *Done for `grovy:entry`:* `version_key` `entry:PATH` and an
   `ident` (device, inode, type, ctime): a file put in its place or changed before the OK is asked about again
   (tested). `grovy:path` (session.new, stream.new, share.new, worktrees) still binds the name only: *open*, the same
   two lines would fix it, but it changes existing commands' asks (a folder's ctime moves with every file in it).
3. **A destructive command typed in the REPL ran without asking** (only `run` of Callables asked). *Done:* interactive
   lines ask with the arguments shown whole, `--yes` in the words skips it; `grovy twig -` runs them as typed, like
   the CLI (whose `grovy files remove` never asks: `destructive` is a hint frontends may or may not act on).
4. **A plugin command could go on after its caller was told it failed.** A plugin command gets 30 s
   (`plugins.ROUTE_TIMEOUT`); past it the caller gets `unavailable` while the thread keeps running. *Done for
   files:* a recursive remove stops 3 s before `call.deadline` and fails saying what was not reached; reading a
   stream for `files.new` stops at the deadline with nothing made. Generally: nothing stops a plugin thread, and a
   command can't declare a longer maximum ("timeouts are the caller's" holds for core commands only).

### Worked around (cost named)

5. **A handle can't be passed where its id is expected.** `files.new --from` is `grovy:stream` (an id string), but
   what a command returns is the handle `{"$stream": id}`: `files new x --from $2.content` failed (`invalid`). The
   REPL now passes a stream handle given for a `grovy:stream` argument as its id (only there: `--text=$1` is the text). A Callable built in twig (`{cmd: "files.new",
   args: {from: $2.content}}`) still fails. *Proposal:* domain types of handles (`grovy:stream`, later promise/cell)
   accept the handle encoding as well as the id (one encoding everywhere, commands.md §3).
6. **A plugin can't read a stream except through the dispatcher.** `files.new {from}` calls `stream.get` as the caller
   in 1 MB base64 chunks (grants and the handle's origin re-checked each time: right, but a registry call and a base64
   round trip per MB). *Proposal:* `grovy.read(handle, caller=)` in the Api (the `Chunks` iterator, on the caller's
   authority).
7. **No convention for "only if absent".** Core has `if_version` (optimistic concurrency on grovy's own objects);
   files invent `if_absent` with `conflict` + `data.exists` (the entry in the way). Transfer (phase 4) uses
   `on_conflict: fail|skip|replace`. Two shapes for the same idea; worth one convention before more utilities copy one.
8. **Errors can't be acted on in the REPL.** A cross-device rename's `conflict` carries `data.steps`, the Callables that
   do it instead (`transfer.new`, then `files.remove`): exactly "actions as data", but the REPL keeps only results as
   `$N`, so `run` can't reach them (you retype them). Suggest keeping the last error as a value (`$err`), or a
   `try`-like line form.
9. **`destructive` is per command, not per argument.** `files.new --no-if-absent` and `files.rename --no-if-absent`
   replace (destroy) what is there but aren't marked; there is `user_only_args`, no `destructive_args`. *Worked
   around:* the REPL also confirms a line given `if_absent: false` (a convention, not a schema fact): the palette
   doesn't. Suggest `destructive_args` (or `destructive` as a twig condition over the arguments).
10. **move/copy aren't verbs.** `files.rename` moves (any path on one file system), so no `files.move`; copying is
    `transfer.new` (phase 4). No registry change.

### From the adversarial review of phase 3 (fixed)

15. **Grants on something inside a folder were bypassed by acting on the folder.** Deny `files.remove(/d/sub/keep/**)`,
    and `files.remove /d/sub --recursive` deleted `keep` (a rename of `/d/sub` moved it out). A grant names resources by
    the arguments, and a folder's argument says nothing of what is below. *Fixed (core):* a resource type
    `grovy:tree` (`grants.TREE`) matched by `Rule.matches_tree` (a glob prefix simulation: deny/ask if the rule could
    match anything below, allow only if it covers all below), and `grovy.authorize(call, resources)` in the plugin Api
    so a plugin can have the caller's grants decide extra resources mid-call. Gap: it can't *ask* mid-call (the ask
    machinery runs before the command), so an ask rule inside is a refusal saying so. A define option naming which
    argument is a tree (when) would let the dispatcher ask before the call.
16. **A deep tree exhausted the daemon's descriptors** (one per level; 1,100 levels against systemd's 1,024): every
    other thread's `open` failed meanwhile. Now at most 32 open, ancestors reopened through `..` and checked.
17. **A replacing write was readable by others while it ran** (temp created `0666 & ~umask`, its old mode applied
    after writing). Now `0600` until just before the rename. Reading the umask without changing it for every thread
    needs `/proc/self/status` (`os.umask` sets it): no portable way.
18. **`files remove ..` named a whole folder by where you stand**, and the REPL's confirmation showed `{"path":
    ".."}`. Now `.`/`..` as the last part is `invalid`; your home, grovy's settings and state folders and what holds
    them are refused outright; the REPL confirms the path as this machine resolves it (computed in the REPL with
    `corecmds.canonical_entry`: there is no "resolve without running" command a client can call; the hub has one for
    peers, `/api/peer/resolve/NAME`. Another machine's line is shown as typed).
19. **A cross-device rename of a link offered to copy its target** (`transfer.new` takes a `grovy:path`), and renaming
    onto another hard link of the same file "succeeded" doing nothing. Now: no steps for a link (`data.link`, a
    sentence), and `conflict` (`data.same_file`) for the latter. Copying a link as a link would need `transfer.new`
    to take a `grovy:entry` `from`: left as is.
20. **Temporaries left by a crash** are now removed by the next write in that folder (only ours, by exact name, owner,
    and age).

### Open (decisions)

11. **Should `files.remove` by a caller other than you ask by default?** Defaults are permissive ("grovy protects the
    user's decisions, not a fence around Claude"), and Claude Code's own permissions already gate `rm`, but a session
    reaching `files.remove` through grovy is not gated by them. Not decided; today it is allowed like every command,
    and a grant can say `{"ask": ["files.remove"]}` (which now binds the OK to the entry shown).
12. **A peer stream as `from` writes on the peer.** A hub proxy of a peer's stream routes the whole call to that peer
    (peercmds.route), so `files new ~/x --from $peer_handle` without `--machine` makes `~/x` *there*. Consistent with
    today's rule and with the open proposal ("a stream argument from another machine is read here") it would change.
13. **Recursive remove crossed a bind mount of the same file system** (same device: data outside the tree was
    deleted). *Fixed after review:* `/proc/self/mountinfo` is read once per remove; no mount point inside (by path, or
    by the device and inode it shows) is entered, the path itself being one is `conflict`, and an unreadable mountinfo
    on Linux refuses. Elsewhere only a device change is seen; a mount made during the walk isn't.
14. **Not reproduced:** once, a REPL `watch … | _.map(_.name)` said "a read command" for a known command; the same
    line then worked every time. `Repl.find_command` turned a failing `command.list` into "no such command" for this
    machine, so a transient error there read like that. *Fixed:* a NOUN VERB line whose command list can't be had
    says why (tested); the transient error itself is unexplained.

## Phase 4 (Api.promise, the job helper, transfer.*)

### Fixed in grovy

1. **A promise could only be followed, not read or awaited.** `objects.promise_new/settle` existed with no command;
   the only reader was `grovy watch --handle ID`, whose first message is `pending` and which a CLI can't stop at
   "settled". Added the smallest thing consistent with `stream.get {stream, wait}`: **`promise.get {promise, wait}`**
   (core, read, caller-independent, `depends` `promise:ID`, invalidated by `_bump`/`_detach`), and the domain type
   `grovy:promise`, which `peercmds.route` treats like `grovy:stream` (a hub handle standing for a peer's promise routes
   the call there). `grovylib/objects.py` `promise_get`, `grovylib/corecmds.py`.
2. **A plugin's objects were always the plugin's own.** `Api.cell/stream` made objects with origin `plugin:NAME`: a
   job started by a session kept its handles readable after that session's grant was revoked, and its streams counted
   against nobody's quota. `cell`, `stream` and the new **`promise`** take `caller=` (a call the plugin was given, or
   its `.caller`): the origin is that call's command and resources, re-checked on every access. `PluginCall` gained
   `resources` for this. Not a new primitive.
3. **No stable "who" for plugins.** Rules compute a session's stable id (`rules._ident`, sessions.json `created`), but
   a plugin had only `call.caller` (a name that changes on rename and is reused by a new session). Added
   **`grovy.principal(caller)`** (`user`, `local`, `session:<created>`, `peer:...`, a rule → its creator; None when it
   can't be told). Suggest rules and plugins share one implementation (today two: `rules._ident` and
   `Api.principal`).
4. **`grovy.fn` / `grovy.where`** (phase 1) serve `transfer.list --where` unchanged.

### Worked around (cost named)

5. **Plugins can't declare a default ask.** The cross-session default ("acting on another's thing asks") is a static
   table (`grants.DEFAULTS`, `CROSS_SESSION`/`SESSION_ONLY`, conditions over `r.by`, which only `grovy:session`
   resources get, from `registry._started_by`). A plugin can't add `transfer.cancel` acting on another principal's
   transfer to it. Done instead: anyone but the owner and you gets `not_found` (as rules do), so nobody else can act
   on one at all. Cost: no "ask the user" path for a session that legitimately needs to cancel another's transfer.
   **Proposed core hook (smallest):** let a domain type declare `owner(value, call) -> principal id`
   (`grovy.type(..., owner=fn)`), give every resource a `by`/`owner` in the condition input from it, and add one
   default ask rule: `{"rule": "*", "when": "c => c.resources.any(r => r.owner != null && r.owner != c.caller.id)"}`
   (plus `caller.id` = `Api.principal` in the condition input). Plugins then get the same default as sessions
   without listing commands in grovy's table.
6. **Callables from another machine name no machine.** `transfer.new --machine pc` returns `cancel: {cmd:
   "transfer.cancel", args: {transfer: ID}}`; run as given on the hub it is `not_found` (the hub has no
   transfer.cancel, or worse, a local one with another meaning). `rewrite_result` rewrites handles and session names
   but nothing marks a Callable as pc's. Done: documented (call it with `--machine pc`); tested as `not_found`.
   **Proposed:** a Callable may carry `machine` beside `args` (as every transport already does: `?machine=`, socket
   `"machine"`), `rewrite_result` adds it to `{cmd, args}` records in a peer's result, and rules / the REPL's `run`
   / the palette honour it. This is what location transparency needs for every job a peer runs.
7. **The hub's grants can't see a forwarded call's paths.** `grovy:path` isn't one of `peercmds.ROUTED`, so for
   `transfer.new --machine pc` the hub's resources are only `("grovy:machine", "pc")`: a hub rule can say
   `transfer.new(pc)`, not `transfer.new(pc:/home/x/**)`. pc's own grants see the canonical paths. Same for
   `files.*` (phase 1). Open: a `MACHINE:/path` form for paths, if hub-side path rules are wanted.
8. **Grants are checked when a job starts, not while it runs.** Its handles are re-checked on every use (fixed by 2),
   but the copying itself keeps going on the authority it had at `transfer.new`. A long job could re-check its origin
   between files if the Api had `grovy.authorized(call)` (one `registry.authorize` of the call's command and
   resources); not added (no second user yet).
9. **A rejected promise carries no data.** `promise_settle` keeps `{code, message}` only, so a failed transfer's
   result says "3 of 40 failed" and the details are in `transfer.get` (`failures`, `conflicted`) and the log. A
   rejection with `data` (the CmdError shape) would make the promise self-contained.
10. **No unload hook for a plugin's threads.** A job thread outlives `Plugins.unload` (only a restart ends it); after
    unload every Api call raises RuntimeError, which the helper swallows at the end of a job. Tests simulate "grovyd
    died mid-copy" by leaving the job's thread blocked forever and starting a second Store on the same folder.
    Suggest `grovy.on("unload", fn)` if live reload ever comes.
11. **`data_dir()` is `core.state_dir()`, not the Store's folder.** Two Stores in one process (the tests' hub and
    peer, a restarted Store) share a plugin's data dir unless `GROVY_STATE_DIR` is patched around the load.
12. **Known<T> isn't a schema type.** `total` is `{"type": ["integer", "object"]}` (as machine.* does on shell-p2): a
    frontend can't tell a Known integer from any object without looking for `$unknown`. A `{"known": SCHEMA}` form in
    the schema subset would let the CLI and page render "unknown (counting)" alike.
13. **Rules → notification.** With phase 2 merged, a rule observes a transfer's completion and acts with
    `notification.new` (tested; the guide's example).
14. **Copy and move have no verb.** `transfer.new` (noun `transfer`) avoided adding `copy` to `registry.VERBS`; a move
    across devices is a transfer then a `files.remove` (phase 3), composed by the caller.

### After review (phase 4)

15. **A forwarded session's identity is its name.** `peer:HUB/session:NAME` is all a peer learns of a hub session
    (`peercmds.header_for`), so anything a peer keeps "owned" by it (transfers here; the same would hold for rules
    or streams keyed by principal) passes to a later hub session given that name. Not changed (it's the peer
    protocol): documented in DESIGN ("Jobs and transfers") and `Api.principal`'s doc. **Proposed:** the hub sends
    the session's stable id too (`hub/session:NAME#CREATED`), and principals compare on it.
16. **Settling re-checked the origin.** `promise_settle`/`stream_finish` re-check the creator's grant, which is right
    for a command caller but wrong for a plugin finishing a job: a grant revoked mid-run left the result pending and
    the log open for ever while the record said done. **Fixed:** `check=False` from the plugin objects (the Resolver
    and Writer are the authority; reads still re-check the origin).
17. **No byte-safe representation of a path in JSON.** Names that aren't UTF-8 reach a plugin as surrogate-escaped
    str, which `json.dumps(ensure_ascii=False)` (the registry's encoding) can't write: one such name failed a whole
    transfer. Transfers show them with `\xNN` escapes (documented); grovy has no common convention (files.list on
    phase 1 has the same exposure). **Open:** one rule for every command returning paths.


## Phase 6 (http.server.*)

### Fixed in grovy

1. **A job's last progress could be lost.** `Jobs._tell` dropped a progress message inside the 0.25 s interval with
   nothing scheduled after it: a burst of requests (or a transfer that stalls) left watchers and the job's cell on a
   stale value until the next event, maybe never. *Fixed:* the last change of a burst is told at the end of the
   interval (a timer per job). Regression: the server's cell must reach `served == 7` after 7 quick requests.
2. **Authority was fixed at start** (phase 4 finding 8: "`grovy.authorized(call)` if a second user comes"). A server
   is that user. *Added* `grovy.authorized(call)`: one `registry.authorize` of the call's caller, command and
   resources (only `allow` counts; never raises). The server checks it before every request and every 2 s, and
   stops `failed` when it no longer holds. Transfers could adopt it between files.
3. **The job helper assumed its commands were NOUN.\*.** A plugin named `http` with noun `server` would have had
   Callables `server.cancel` and keys `server:ID` (shared across plugins). *Added* `prefix`, `cancel_verb` and
   `present(view, record)` options (the server shows `starting|serving|stopped|...` instead of the job's states,
   `requests` for `log`, `stop` for `cancel`, to every reader alike).
4. **No way for a job to notice its plugin going** (phase 4 finding 10). `ctx.cancelled()` is now also true once the
   plugin is unloaded, and a job ending after that leaves its record as it was (the next start says
   `interrupted`), as a process exit would. That is how a server releases its port in the restart test. Still no
   general `grovy.on("unload")`.
5. **A plugin couldn't declare `user_only_args`.** `DEFINE_META` lacked it; added (registry already had it).

### Worked around (cost named)

6. **`user_only_args` is presence-based.** "A non-loopback bind is yours" can't be said: the dispatcher refuses any
   value given by anyone but you, before defaults are filled. So a session can't even ask for `::1`; it gets the
   default 127.0.0.1. **Proposed:** `user_only_args` entries with the values others may give
   (`{"bind": ["127.0.0.1", "::1"]}`), checked in `registry.call` and `peercmds.forward` alike.
7. **A plugin can't hand a live object to its own job.** The bound socket must be made in the call (so a port
   conflict is the call's `conflict`) and used by the job's thread; `jobs.new` takes JSON args only. Done with a
   module-level hand-over table and a condition the job waits on (10 s), plus a timer closing a socket no job took.
   A `jobs.new(..., context=obj)` (in memory only, handed to `run` as `ctx.context`) would remove that.
8. **"Port" isn't a resource.** Grants see `grovy:path` (the root) only: a rule can't say "this session may serve
   ~/site, but only on 8000". No `grovy:port` type was added (no second user).
9. **The record is persisted though the server can't survive a restart.** Fine (it says `interrupted`), but each
   request's progress rewrites `jobs.json` at most every 2 s while serving: a busy server costs a small write every
   2 s. A per-field "don't persist" for progress would avoid it.

### Open (decisions)

10. **HTTP client: not implemented.** An `http.request.send {url, method, headers, body: stream?}` fits the
    abstractions: the response a record `{status, headers}` plus a body `$stream`; a long download a job (a
    `transfer` whose source is a URL). The problem is authority, not shape: it is grovyd reaching the network on a
    caller's behalf. A contained session (tups, a sandbox with no network) or a rule would get the daemon's
    network: the LAN, localhost services (grovy's own port included, minus the cookie), cloud metadata endpoints;
    a peer's forwarded caller would reach the network *from the peer*. It needs a grant resource for URLs (a
    `grovy:url` type with host/scheme matching, canonical: lower-cased host, resolved IP checked against
    private ranges at connect time, redirects re-checked), and a default (deny for every caller but you, probably).
    Decide that before writing the command.
11. **Symlinks inside the root are refused, even ones that stay inside.** The simplest rule that can't be raced
    (checking where a link points then opening it is a TOCTOU). Following links that stay under root would need
    `openat2(RESOLVE_BENEATH)` (Linux 5.6+, not in Python's os module) or a userspace resolver walking each link's
    target with the same descriptors. A site using links (`current -> v2`) gets 403s.
12. **Same-site with grovy.** Cookies are per host, not per port: a served page on `localhost:PORT` is same-site
    with grovy on `localhost:7333`. Grovy's cookie is HttpOnly and its API refuses cross-origin calls, so this is any
    local dev server's exposure; a `CSP: sandbox` header would isolate served pages but break ordinary sites
    (storage, same-origin fetches). Not added; documented.
13. **No declared "ask before" for a command that leaves authority running** (found in review). On a shared host a
    session could serve `~` under the permissive defaults; the capability URL keeps other accounts out, but the
    user never decided. `other_session` asks only across sessions; a plain default ask (a new mode for any caller
    but you) would turn into a deny for `http.server.new`, because it makes handles whose origin is re-checked on
    every use, and the server re-checks `grovy.authorized` while it runs: an OK covers one call, never a lifetime.
    *Not done; documented* (DESIGN "HTTP servers": grant `deny`/`allow` patterns to require or scope it).
    **Proposed:** consent that lasts as long as what it created: an OK on a handle-making call records a grant-like
    "approved origin" (that caller, that command, those resources, until the job ends), which the origin re-checks
    and `grovy.authorized` accept; then `other_session`'s sibling `ask="others"` could be declared by plugins.

### From the adversarial review of phase 6 (fixed)

14. **Loopback is not private on a shared host.** Any account could read a served folder. Every server now has a
    capability prefix (`/SECRET/`, constant-time compare, 404 before anything else); `url` carries it.
15. **DNS rebinding**: no Host check. A Host that isn't an IP literal, `localhost`, or the server's port is 400.
16. **A dup'd root shared its directory offset**: concurrent listings each got part of the entries. Each request
    opens its own descriptor of the root (`openat(root, ".")`).
17. **Caps let two sessions take every slot, the user's too.** The user is exempt; others 4 each, 16 together.
18. **One 256 KB `sendall` per IO_TIME** cut readers slower than ~8.7 KB/s; sent 16 KB at a time now.
19. **A failing progress save leaked a connection slot** (`show()` ran outside the `try` that releases it); `show()`
    never raises now.
20. **Listings**: names with a control character or backslash (unfetchable) are skipped; only the names shown are
    stat'ed. Hard links inside the root are served (documented).
21. **Job cell publishes could land out of order** (a handler's progress view taken before `stopped`, set after it).
    One publish at a time per Jobs (`publish_lock`, outside `self.lock`).

## Phase 5: taskmgr.process.*

1. **A plugin couldn't declare a default ask.** "Acting on another session's things asks by default" lives in
   `grants.DEFAULTS` as a fixed list of core command names (`CROSS_SESSION`, `SESSION_ONLY`); a plugin command had no
   way in, and adding `taskmgr.process.stop` to that core list would make core name a plugin. *Done (smallest hook
   consistent with the defaults):* a command option `other_session="ask" | "ask_sessions"` (`registry.Command`, and
   `grovy.define` for plugins): the defaults get one more ask rule for that command with exactly the condition of
   `CROSS_SESSION` or `SESSION_ONLY` (`grants.OTHER_SESSION_ASKS`, `grants.declared`, inserted by `grants.sources`
   right after the defaults, so `"defaults": false` drops it and an `allow` can't loosen it). Shown in
   `command.get`. *To confirm:* the option name, and that core's own lists could move onto it later.
2. **A plugin's domain type couldn't name the session it belongs to.** The ask's condition looks for a
   `grovy:session` resource (and its `by`); `DomainType.also` can add one, but the plugin Api didn't expose it.
   *Done:* `grovy.type(..., in_session=True)`: canonical values are `SESSION/...` and the call names that session too.
   Declarative (a prefix), so no plugin code runs inside the dispatcher's grant decision. A side benefit: grants can
   name either the session (`taskmgr.process.stop(t1)`) or the thing (`taskmgr.process.stop(self/*)`).
3. **A plugin can't route by machine.** `peercmds.ROUTED` is a fixed set of core types; a plugin type's value can't
   say `pc:`, so `taskmgr.process.stop pc:t1/42@9` isn't possible: it is `--machine pc`, and a forwarded result's ids
   stay the peer's own (only `session` and other known keys get the prefix back), so a listed process id from `pc`
   must be used with `--machine pc` again. *Not done* (a routing change for every plugin type). *Proposal:* a type
   option `routed=True` (its values may carry `MACHINE:`, stripped before the peer's resolve and put back in results
   on the fields the type's `returns` marks as `$ref` to it). Written in DESIGN.md "Known limitations".
4. **No way for a plugin to know whether a key is watched** (phase 2 hit it in core; phase 1's files plugin polls
   blind). *Done:* `grovy.watched(key)` over `Objects.watched` (the accessor is phase 2's, copied identically).
5. **No pane pids for a plugin.** The process trees start at each session pane's process; only core
   (`tmuxctl.pane_owners`, `Store.panes`) knew them. *Done:* `grovy.panes(fresh=False)` (the identity cache: a pane
   list only answers "this pid is in session X" from the cache, "in none" asks tmux again; tmux failing raises,
   never "no sessions").
6. **Two sampler bugs phase 2 found apply to any sampler, and nothing shares them.** A call between two sampler
   rounds replaced the value without invalidating (the watch missed the change), and an idle sampler stopped while a
   watch was being set up. taskmgr does what machine.* does (a measuring call invalidates when the value changed;
   a call keeps an idle sampler alive). *Proposal:* a small shared "sampled read" helper (not a primitive): measure,
   dead-band, invalidate on change, run only while `watched`; machine.get and taskmgr would both use it.
7. **The CLI prints an Unknown as raw JSON in a table** (`{"$unknown": {"reason": "measuring: ..."}}` in the CPU
   column). *Not done* (cmdcli is shared with the REPL work). *Proposal:* tables show `?` (and `--json` the value).
8. **`Known<T>` in schemas** (as phase 2): `{"type": ["integer", "object"]}`; a `where` on a Known field needs `??`
   or it is `invalid` for the whole list, which is right but surprising the first time ("_.cpu > 50" fails as soon
   as one process is still being measured). The error says to use `??`.
9. **Consent and identity.** An ask's consent is bound to the versions of what it names; a plugin type has no
   `version_key`, so the process itself has none. Not needed here: the id carries the start time, so the OK names
   that one process, and stop checks the start time again before each signal (through a pidfd where the system has
   one, so check and signal name the same process). The session resource does carry the session's version and
   stable id. *Note:* a plugin type whose things change identity in place would need `version_key` in the Api.
10. **Decided, recorded:** no process start (a contained session would escape its container), hence no output
    stream either (output only for what grovy started, and taskmgr starts nothing). A pane's own process (the
    session's Claude) is listed but not stopped: `session.stop` owns that, with its own grants. Claude Code's own
    background tasks stay in `session.get` (`tasks.py`); taskmgr doesn't duplicate them.
11. **Forwarded callers and `ask_sessions`: a hole, found in review, fixed.** I had written "same as `session.stop`";
    it wasn't. `session.stop pc:a` names a routed `grovy:session`, so the hub resolves it on the peer and asks; a
    `--machine` call naming a plugin type gave the hub only `grovy:machine` (`peercmds.forward` resolved on the peer
    only for routed types), and on the peer the forwarded caller has no session, so `ask_sessions` didn't ask
    either: hub session a stopped pc:a's processes with no ask, and hub grants naming the session never matched.
    *Done:* `forward` resolves on the peer whenever the command has `other_session` or the hub doesn't know the
    command, so the also-session comes back as `pc:a` and the hub's grants and the declared ask apply; the peer's
    `/api/peer/resolve` says `other_session`, and a hub without the command refuses such a call for anyone but
    you (it can't ask). *General lesson:* anything grants rely on that a plugin type adds (`also`) has to survive
    forwarding; a routed plugin type (finding 3) would make this the normal path.
12. **Testing on a shared tmux.** A scratch daemon's "private" tmux via `TMUX_TMPDIR` is ignored while `$TMUX` is
    set (tmux uses the current server's socket): the scratch sessions landed on the user's own tmux server, briefly
    (tagged with the scratch state dir, so the live grovyd ignored them; removed). CLAUDE.md's scratch recipe should
    say `env -u TMUX` (or `tmux -L`, which grovy's own tmux calls don't take).
13. **Read commands leak by default** (found in review). `process.list` gave every session's full command lines
    (tokens, `-p` passwords) to any session, `local` and forwarded callers; `session.get` already trims what
    non-user callers see, but nothing in the Api helped a plugin do the same, and a shared (caller-independent)
    computation can't. *Done:* `grovy.mine(caller, session)` (the user, the session itself, a session it started:
    the defaults' own exemption, `registry._started_by`), and taskmgr hides `argv` from anyone else after the shared
    sample. *Proposal:* a schema mark for private fields (`"private": "session"`) the dispatcher masks, so every
    read gets it right without each plugin remembering.
14. **Smaller review fixes**: another user's process (`PermissionError` on the signal) is `denied`, not a raw
    failure; an id whose session part isn't the process's session is `not_found` even with a start time; a new
    process costs one reading of its own instead of re-baselining everything (and known processes are measured over
    the whole interval between samples); "never a session's Claude" is only true when Claude is the pane's process
    (a non-exec `GROVY_CLAUDE` wrapper makes Claude an ordinary child): documented as such.

## Phase 7: copying between machines (xcopy, the REPL's `copy`)

1. **A rule on a machine didn't bind a call routed there by a handle** (fixed). `peercmds.route` gave the hub's
   grants only the handle (`("grovy:stream", HID)`) when a hub proxy of a peer's stream routed the call, even with
   `--machine pc`: `deny files.new(pc)` was bypassed by `files.new --machine pc --from H`, and `deny stream.get(pc)`
   by any proxied read. Now `("grovy:machine", m)` is always among the resources of a routed call. Regression:
   `test_peers.TestPeerCommands.test_a_rule_on_the_machine_binds_a_call_routed_by_a_handle`.
2. **A forwarded call's body is at most 256 KB** (`grovyd.MAX_BODY`), and going over it reads as "sent, but no answer
   came (Broken pipe): it may have run on pc": the peer refused before reading, so nothing ran, but the caller is
   told to check. *Worked around:* xcopy sends 128 KB at a time. **Proposed:** the hub checks the size before
   sending (`invalid`, saying the limit).
3. **`files.get`'s content can't be removed** (P1.8 bites): a tree copy reading each file through `files.get` would
   leave one stream per file and hit the 500-stream cap for `local` on the source. *Worked around:* xcopy reads with
   `stream.new {path}` (which gives the writer) and removes both streams after each file. Cost: the source read is
   governed by grants on `stream.new`, not `files.get`.
4. **`files.new` makes files and folders only**: no links, no mode, no mtime. A relayed copy copies content; links
   and special files are reported as failed (`data.failures`), never silently dropped. **Proposed:** `files.new`
   `mode`/`mtime` and a `link` target, or `transfer.new` taking a stream source.
5. **A relayed file must land within `files.new`'s 30 s** (the plugin deadline), since `files.new` on the
   destination reads the relay stream as it is written: about 3.3 MB/s for a 100 MB file (also `NEW_MAX`). A
   daemon-side job (routing decision) removes both limits.
6. **The relayed copy is not a job** (decide, = P3.12): it runs in the caller, dies with it, and has no watch, log or
   promise; every byte passes through the caller's machine (pc→pc2: through the hub) as base64. Ctrl-C stops it
   cleanly: the file being written is never placed (the relay stream fails, so `files.new` writes nothing), the
   files already placed stay (as a cancelled transfer). Proposal: `docs/routing-proposal.md`.
7. **A transfer's conflict rejects as `failed`** (with `conflicted` in the record), while files.\* say `conflict`.
   xcopy maps a fail-mode transfer with conflicts to `conflict`. **Proposed:** the job's rejection carries the code.
8. **No name for "this machine"** in `pc:/path`: a REPL started with `--machine pc` can't name a local path in
   `copy` (a bare path is the line's machine). Same root as P2.9 (no canonical machine identity).

## Integration review (security, branch `shell`)

1. **grovy's own folders were reachable through the file utilities** (critical). A session, a `local` program, a rule
   or a forwarded caller could `files.new` over `~/.config/grovy/grants.json` (= `grant.set`), drop
   `plugins/evil.py` (= `plugin.enable`: code in grovyd), `files.rename` a file into them (`to` was never guarded),
   `files.get` / `transfer.new` the login token (= `login.get`: become you), and rewrite sessions.json or jobs. Only
   http.server (by device and inode) and files.remove/rename's source refused them. *Done:* one definition,
   `grovylib/protect.py` (settings, state, the default state with the peers' sockets, the sockets' folder), applied
   by `Registry.decide` to every `grovy:path` / `grovy:entry` / `grovy:tree` resource for every caller but the user
   (your rules too, like `NEVER`; grants can't open it), so every command taking a path is covered without knowing
   it: files.*, transfer.new, http.server.new, stream.new `{path}`, share.new, session.new, worktrees, doc. Symlinks:
   paths are canonical; bind mounts: each folder on the way and each folder a transfer or server walks into is
   compared by device and inode. On the plugin Api: `grovy.protected(path, tree=)`, `grovy.own_folders()`.
   *Inherent:* a hard link to one of their files made elsewhere is that file (documented). *Lesson:* "NEVER" commands
   are only as never as the files they keep: a capability over files must know which files are the authority.
2. **Your own secrets are not grovy's to protect** (open, a decision for you). `~/.ssh`, `~/.gnupg`, Claude's
   credentials (`~/.claude/.credentials.json`), browser profiles, cloud CLIs' tokens are readable by any session
   through `files.get` / `transfer.new` / `http.server.new` under the permissive defaults, exactly as Claude itself
   can read them with its own tools. Not added to the protected list (that would be grovy guessing your policy);
   grants.json `deny` rules (`*(/home/me/.ssh/**)`) do it, and now hold for folders above them too (finding 3).
   *Proposed:* a default `deny` list for well-known secret folders, shipped off, offered by `grovy setup`.
3. **transfer.new ignored what the grants say below a folder** (high). With `deny *(T/keep/**)`, copying into T with
   `replace` overwrote T/keep/precious; with `deny *(P/secret/**)`, copying P copied the secret. *Done:* a folder's
   `from` and `to` are decided as `grovy:tree` (a deny or ask rule on anything inside refuses, as files.remove does);
   the `data.steps` a cross-device files.rename hands out inherit it.
4. **http.server.new ignored tree denies** (high): `deny *(R/sub/**)`, yet `GET /SECRET/sub/b.css` was 200. *Done:*
   the root is decided as `grovy:tree` at start and at every re-check (before each request, every 2 s): such a rule
   refuses the server, and one added later stops it.
5. **notification.new's caps multiplied** (medium): each rule had its own bucket (32 rules × 30 an hour; recreate them
   for fresh bursts), each `local` connection its own (keyed by `id(conn)`, fresh per CLI call), and buckets were
   never dropped. *Done:* one bucket per principal (all `local` programs share one), a rule charged on its own and on
   its creator's (your rules share one), idle buckets (an hour without a send) dropped. *Cost:* a chatty session or
   script can now silence its own rules' notifications (never anyone else's).
6. **Composition serves dotfiles** (low, by design, a decision for you). http.server refuses names starting with `.`
   in URLs, but `transfer.new ~/.aws ~/site/aws` then serving `~/site` publishes them under a plain name: each step
   is allowed on its own. Only growing the protected list (finding 2) or deny rules close it; noted, not changed.

## UX pass A: the frontends and twig (branch `shell-ux-a`)

From the hands-on review (`grovy twig`, `grovy NOUN VERB`, `grovy watch` used for real work).

1. **Rough edges, fixed** (UA.1). `grovy stream get ID | head` and `grovy watch … | head` died with a
   BrokenPipeError traceback (now exit 141, quiet; the REPL stops instead of printing "internal error" per line).
   REPL completion inserted `with space.txt` unescaped, which then read as two words (now quoted as the word was
   begun). `grovy stream get` refused the `--max`, `--wait` and `--stream ID` that `grovy help stream.get` lists,
   ignored `--json` and said "grovy: grovy stream get …" (now bytes with `--from/--max/--follow/--stream`, the
   command's JSON with `--json`/`--wait`). Usage lines upper-cased enum values (`"FAIL" | "SKIP"`, which don't
   type). `grovy files lst .` was argparse's "invalid choice: 'files'" (now "no command 'files.lst': did you mean
   files.list"); `grovy help twig` / `help watch` said "no commands on 'twig'"; the REPL's `help files.list` was a
   twig error and a bare `files` an unbound variable. The REPL's local-time columns missed `ended`, `last_seen`,
   `last_run`, `last_request` (superseded by format hints, UA.4).
2. **Handles vs ids** (UA.2). Results carry handles (`{"$promise": id}`), commands take ids (`grovy:promise`, a
   string of at most 32): `promise get $1.result` failed ("at most 32 characters"), and the REPL showed 8 hex digits,
   so the id could only be found with `--json`. *Done (frontends):* `cmdcli.handle_id` takes a handle's id wherever
   a domain type other than a path is taken (CLI and REPL, which shares `parse_args`); the REPL shows whole ids.
   *Open (registry):* the dispatcher could accept a handle for its own kind of domain type (`grovy:promise` ←
   `$promise`), so `grovy call`, the page and agents get it too; that is a schema/registry change, not made here.
3. **Help that isn't about commands** (UA.3). twig, `watch` and the older subcommands had no `grovy help` entry;
   topics now cover twig (syntax, every built-in: a test checks `twig.ARITY` against the list) and watch.
4. **No shell escape** (noted). `!ls` parsed as twig's `not(ls)` ("unbound"). It is now refused with a reason: a
   line means the same in every frontend (script, web REPL, `@pc`), and an OS command would run outside the
   dispatcher, grants and the phone's view; it belongs to your own shell. `!x` on a binding stays twig.
5. **One renderer, from schema hints** (UA.4). The CLI printed records as JSON and tables with raw epochs and byte
   counts, cut piped tables to 80 columns, `grovy watch` printed `{"version", "result"}` lines, and the REPL had its
   own renderer with a hard-coded list of time columns. *Done:* `grovylib/render.py`, shared by all three (`--json`
   stays raw), driven by a new schema keyword, `format` (`bytes`, `time`, `duration`: display only, an unknown value
   refused at definition, like any schema typo), with a by-name fallback for commands that declare no `returns`
   (files.list has none). Annotated here: http.server.*; **machine.\*, transfer.\*, taskmgr.\* are left for the
   branch that owns those files** (a ready patch: machine memory/disks/uptime/last_seen, transfer times and
   bytes/total, taskmgr rss/started; until then the by-name fallback covers all but machine's memory and disk totals,
   whose names, `total`/`free`, are too generic to guess). *Limit:* twig records have no key order (by its spec), so
   the frontend recovers column order from the source only where it is visible (a record literal or `pick` list at
   the end of the line's last twig); `group_by`, `merge` and records from commands keep code-point order. A real fix
   would be an order-preserving record in twig's value model, a spec change, not made.
6. **`now`** (UA.5, UA.8). twig is deterministic and has no clock, and nothing gave it the time: `--where '_.mtime
   > now - 3600'` was "unbound". *Done:* `now` is a name the frontend provides (the REPL in every line, `grovy twig`,
   and the CLI binds it into a `--where`/`--map` core as `let now = …;` before sending), documented as such, not a
   built-in. *Noted:* a watch's map or a rule's twig keeps the `now` it was sent with; for "older than an hour" in a
   long-lived watch, zip `{"every": "1m"}` (whose value is the time) instead. A watch-side `now` would be a
   watches.py feature (a volatile input), not made.
7. **New built-ins and older daemons** (UA.6). `glob` and `bytes` are new built-ins under the same twig `VERSION`
   (1, "only ever added to"): a REPL or hub sending `glob(...)` to an older grovyd or peer gets "unknown function
   glob", correctly refused but only at the far end. *Open:* a built-ins level in the peer hello (P2.7) would let the
   hub say "pc's grovy is older" up front.
8. **`_ => _`** (UA.7) was a parse error ("unexpected '=>'") and `(_) => 1` "name it", though the core it would make,
   `["fn", ["_"], e]`, is exactly what `_` already desugars to. *Done:* `_ => e` writes the placeholder's function
   out (its body a boundary of its own), `to_text` prints it back, round-tripping cores that used to print as
   `it => …`. `_` stays refused as one of several parameters or in a pattern.
9. **Shell basics in the REPL**: `cd`/`pwd` (the REPL's folder, carried as each call's `cwd` through a new
   `cmdclient.CWD`, never the process's), a read command's missing path is `.` (CLI too), `${x}` inside words,
   `glob(s, pattern)` and `bytes("1.5M")` built-ins (both evaluators, conformance cases, 0 divergences in the
   differential fuzzers), field hints (`size > 10` → "did you mean _.size?", from the checker, which knows the input
   schema; and in the REPL for an unbound name that is a field of a value at hand). bash completion (UA.9) now asks
   grovyd for a command's options, enum values and domain ids (transfers, servers, rules, processes), bounded at
   0.5 s, falling back to what it did before.


## UX review fixes (branch shell-ux-b)

1. **No recursive listing; over 10,000 entries refused.** `files.find {path, where?, max_depth?, limit?, after?,
   sort_by?}` → `{items, next, skipped}`: depth first in name order, so the cursor is simply the path where a page
   stopped (no server state, survives a restart). Pages end on `limit`, a scan budget or the call's deadline. What
   the grants refuse inside is skipped and named, not a refusal of the whole call: a tree check first (nothing more
   asked when the whole tree is allowed), then entry by entry only in folders that hold a rule. `files.list` pages
   with `limit` and `after` (a name), and its >10,000 refusal says how. `sort_by` on find needs one page (else
   `invalid`): sorting a page would read as sorting everything. /usr/share (465k entries): 11 s in 47 pages.
2. **transfer 23x slower than cp.** Small files are fsynced in batches of 128 (32 at once), then placed, then their
   folders fsynced, then counted done: 25.2 s → 5.2 s for 20,000 files (cp -r 0.8 s, no fsync). `syncfs` was ~30%
   faster in a bare loop but syncs everyone's writes and reports errors per file system: not used. The job journal is
   append-only for new partials (it was rewritten whole per file: quadratic in a batch).
3. **A job couldn't fail with `conflict`; an interrupted transfer said `bytes: 0`.** `JobFailed(..., code=)`;
   an interrupted transfer's `bytes` is Known-unknown with why (its record was up to 2 s stale and counted the file
   being written, removed since).
4. **taskmgr read 500% for one busy thread at first**: the window started after the /proc scan.
5. **A rule made from the terminal notified as `error`** (urgent, "failed" on the phone): news is `done`.
6. **machine.get watches fired every sample** on a 256 GB, 64-core machine: the dead bands were absolute (64 MiB,
   0.1 load). Now the bigger of that and a share of the total (1% memory, 0.5% disk, 1% of cores for load).
7. **Odd names** (review): one non-UTF-8 file name made files.list fail for the folder (and the phone browser, the
   REPL, xcopy). Shown escaped like transfer's log, exact bytes in `raw_path`/`raw_target`. Such an entry still
   can't be named in a command (JSON paths are text): xcopy fails it alone, saying so; transfer.new of its folder
   copies it. A `grovy:path` form for raw bytes would be the fix (open).
8. **xcopy cleanup** (review): a Ctrl-C while a stream (or a transfer) was being made left it unknown to anyone;
   now such calls finish (`_shield`) and every exit removes both streams. A lost socket ended the report `running`:
   now `failed`. The REPL's message for a same-machine copy now always finds `transfer` in the report.
9. **`--wait`** for any command whose result hands out a promise: client-side only (`cmdclient.settle`), exit status
   from the settlement, `unavailable` when its own limit runs out (the job goes on).
10. **Forwarded calls over 256 KB** (P7.2): not done here (peercmds.py is another branch's now). Patch: in
    `peercmds._send`, encode the body first and, past `peers.BODY_MAX` (= `grovyd.MAX_BODY`, 256 KB), raise
    `CmdError("invalid", f"{p.name}: the call is {n} bytes, more than a machine takes ({BODY_MAX}): send less at
    once")` before connecting: nothing ran.

## files2: the file utilities (grep, hashes, diff, du, head/tail, chmod, links)

1. **No verbs for search, hash, diff, du** (noted). `registry.VERBS` has none of them; rather than add four verbs,
   each is a sub-noun: `files.line.find`, `files.hash.get/new`, `files.diff.get`, `files.usage.get/new`,
   `files.set`. The REPL's shell names (`grep`, `sha256sum`, `du`...) make them reachable by habit. Decide: whether
   `search` deserves a verb once the grovy-wide search (branch `search`) lands; `files.line.find` already has the
   provider shape (`query`, `path`, paged items with `kind` and an `open` Callable).
2. **Python's `re` can't be interrupted** (worked around). A backtracking pattern holds the GIL; a plugin thread
   can't be stopped, so the call's deadline would not bound it. Regexes run in a child process killed per file
   (10 s); a literal stays in-process. Cost: a process start per regex page; up to 10 s of CPU per hostile file.
   difflib (can be quadratic) runs the same way. A general "run this pure function with a CPU bound" helper in the
   plugin Api would serve both (open).
3. **A job's run can't ask the grants** (worked around). Jobs persist `args` only and the call is gone, so a job's
   walk can't check folders the way `files.find` does: `files.usage.new` asks about the whole tree up front (deny or
   ask inside it → refused for anyone but you), transfer does the same. Carrying the caller in a job (in memory, with
   the record saying so) would let jobs walk like calls (open).
4. **Sync or job: one shape per command** (noted, the design picked). `files.hash.get` answers in the call (to 1 GiB
   and its deadline), else `unavailable` with `data.steps` = the `files.hash.new` Callable; jobs per small file would
   hit the per-session caps (200 kept). An error's data isn't a `$N` in the REPL, so `run` can't take the step
   directly: the message names the command (open: keep a failed line's error data as a value).
5. **A part of a file needed a core change** (fixed). `stream.new {path, offset, length}`: a ranged path stream,
   verified like the whole one. Consequence (open): `tail` of a log that grows before it is read is `conflict`;
   a copy for small parts would lose revocation (a data stream's origin doesn't name the path). `tail -f` deferred.
6. **Plugin results are checked strictly** (noted): a `returns` schema with `properties` rejects any field it
   doesn't list unless `additionalProperties: true`, so job records (which carry `who`, `watch`...) need it. Easy
   to trip over; the error is clear.
7. **Paged records rendered as a JSON blob** (fixed): `render.lines` shows a record holding lists of records as
   tables (a page's items first, its other fields on one line): `files find`, `files line find`, `files usage get`.
8. **`touch` of a missing file** (noted): `files.set` never creates, so the REPL has no `touch` short name (it would
   fail where a shell's succeeds). `files new` creates.

### From the round 2 review (fixed, branch `fix2-files`)
9. **A forged `after` with `..`** reached a denied file outside the searched folder (`files.line.find`): only the
   prefix was checked, the grants were asked of the non-canonical path, and the walk opened `..`. Cursors with an
   empty, `.` or `..` component are now `invalid`; every folder on the way is asked; `max_depth` and `where` apply
   to the resumed file.
10. **chmod's symbolic modes** differed from GNU chmod (`=r` kept umask'd bits, `a-x+X` looked at the old mode, a
    folder's setgid cleared by `0755`): now gnulib's algorithm, checked against `chmod` over 3,240 cases.
11. **A regex search under a short deadline** gave back the same `next` forever: a page that began on the slow file
    now skips it, said.
12. **Literal search held ~3× the file** (list, join, text: 394 MB for 128 MB): now searched a block at a time.
13. **head/tail could serve one file's range of another** (replaced between the count and the stream): `stream.new`
    takes the counted file's `identity` and is `conflict` otherwise.
14. **diff's counts missed lines starting `++`/`--`**; **hash/usage jobs never re-checked authority** (item 3's
    "carrying the caller in a job" is what `jobs.new(context=call)` does: they now stop, `denied`, once revoked).

## Round 2: archives and the environment (branch `archive`)

`archive.new/list/open` + `archive.job.*` (plugins/archive.py), `env.get`, `env.var.*`, `env.program.*`
(plugins/env.py).

### Fixed in grovy
1. **No variadic positional.** `from` is a list of paths, and the CLI/REPL took a list only as JSON
   (`--from '["a","b"]'`). `cmdcli.parse_args`: a last positional that is a list of words or paths takes every word
   left (`grovy archive new out.tgz src docs`); as an option one word is a list of one. JSON still works.

1b. **`--wait` was the CLI's only.** The REPL said `unknown option --wait`: it now takes it the same way
   (`cmdclient.wait_flag`, the promise followed); in `watch` it is refused, saying why.
1c. **A job list wasn't a table once one job had failed** (a failed record carries `failures`): the renderer now
   makes a table when every record has the command's `columns` (transfer list had the same issue).

### Open
- **A page (`{items, next}`) renders as one long record** (`archive list`, `files find`): the REPL needs `| _.items`
  to get a table. The renderer could show `items` as a table and `next` under it; a paging convention (P1.11) would
  let it know the shape.

### Worked around (cost named)
2. **One job helper per plugin.** `grovy.jobs` keeps its records in `data_dir()/jobs.json`: two helpers in one
   plugin (make and extract) would overwrite each other's file. One helper with an `op` field in the record; the
   commands are `archive.job.*` rather than per kind. A `name=` option on the helper (jobs-NAME.json) would fix it.
3. **The helper's partial outputs are files.** Its default restart cleanup unlinks files and links only; an
   extraction's staging folder needs a `cleanup(record, paths)` of the plugin's own (rmtree, same name check). When the
   record itself is lost (an unreadable jobs.json) the default runs and the folder stays. The default could remove a
   folder named by `partial_name` (fd-based rmtree): small, but a jobs.py change shared by every job plugin.
4. **No verb for extract.** `archive.open {path, to}` ("open it into a folder"): `extract` isn't in `registry.VERBS`
   and adding it was avoidable. Users will type `extract`: a REPL alias table would help (none exists).
5. **fd-safe file helpers are copied per plugin** (`open_dir`, `rename_noreplace`, `_umask`, `shown`: files, transfer,
   http, archive each have their own). Plugins can't import each other; a small `grovy.fs` on the Api (or a shared
   module plugins may import) would keep the O_NOFOLLOW discipline in one place.

### Noted (decisions made here, documented)
6. **Environment values are secrets by default.** Only the user sees every value; others see names, and values of a
   fixed list of plain variables (PATH, HOME, LANG...). A `local` program could read /proc/PID/environ anyway; the
   point is that grovy never hands a secret to a contained session or another machine. Grants can only deny; the plain
   list is code, not a grant (a `when` on a variable name resource would need a domain type per variable: deferred).
7. **Date/time.** twig gets `now` from the frontend and has `duration()`; the renderer shows `format: time` fields as
   dates. What is missing is formatting/parsing dates *inside* twig (`date(now)`, `"2026-12-09"` → seconds), which
   needs a built-in in both evaluators (Python and JS) plus conformance cases: deferred, not worked around.
   `env.get` gives a machine's own clock and time zone (`--machine pc`), which no frontend can know.
8. **Containment is unknown on this base** (no launchers here): env and archive don't depend on it (they never run
   a program). Extraction into a session's folder by a contained session runs on the host as grovyd, like transfer.

### Review fixes (branch `fix2-archive`)
- Folders a deep name needs count toward `max_entries` and 4 KiB each toward `max_bytes`; free inodes checked every
  4096 things made; nothing kept in memory per file or folder (the staging tree is walked instead).
- A zip's central-directory records are counted before zipfile parses them (its end record's count was trusted);
  directory at most 16 MB; `archive.list` of a zip capped at 200,000 entries.
- Merge closes each folder when its merge ends (was one fd per merged folder: EMFILE at ~1500).
- Placing is never cancelled; a `fail` conflict appearing mid-merge is left and reported, the rest placed.
- `fail`'s check no longer looks into grovy's own folders (bind mount): it told what was inside.
- A tar member of an unknown kind with data is one refused entry (its data counted as headers before).
- Documented: an extracted link may lead outside `to` through a link already there (never written through).
- (fix3) Links are resolved following at most 40 links, as the kernel does; a longer chain is refused (realpath had
  no limit: a chain of N links was N²/2 lookups).

### Deferred
- zstd archives (stdlib only from Python 3.14: `compression.zstd`), 7z/rar (no stdlib reader).
- Restoring folder mtimes and owners; hard links kept as links (copies now).
- `archive.list` paging that doesn't re-read a compressed tar from its start (would need server-side cursors).
- `tee`/`sleep`/wait helpers: `files.new --from STREAM` already writes a stream to a file, `promise.get --wait` and
  `--wait` on any job wait; a `sleep` command would only spend a connection. Not built.

## HTTP client (branch `httpclient`)

`http.get`, `http.request.send`, `http.download.*` (plugins/_http_client.py, part of the http plugin).

| # | finding | status | where |
|---|---|---|---|
| HC.1 | a default that only an allow rule opens didn't exist | added: `grants.restricted` | `grants.py` |
| HC.2 | `local` is in the "you" camp for addresses (per the spec) | decide | `grants.ADDRESS_OPEN` |
| HC.3 | two job kinds in one plugin shared one jobs.json | fixed: a folder per extra kind | `Api.jobs`, `jobs.py` |
| HC.4 | a job couldn't keep its call (to re-check authority) | fixed: `jobs.new(context=)` | `jobs.py` |
| HC.5 | an ask can't be answered mid-request (a redirect's hop) | noted: refused, saying so | `_http_client.hop` |
| HC.6 | a blocked read ignored cancel/revoke until its timeout | fixed: a guard shuts the socket | `Guard` |
| HC.7 | render had no way to show a long text field or a header map | added: `format: "text"`, nested flat records | `render.py`, `schema.FORMATS` |
| HC.8 | `user_only_args` lets others pass `false` | noted (fine for `insecure`) | registry |

1. **A default that only an allow rule opens (HC.1).** The spec wanted non-public targets closed for everyone but
   you and local, and openable by grants. In v2 a built-in `deny` (or `ask`) can never be loosened by an `allow`
   (deny > ask > allow across sources), only by dropping every default (`"defaults": false`). *Added* the narrowest
   rule that does it, one grovy-level concept and no new primitive: a resource of type `grovy:address` whose
   value isn't `public/...` is **not covered by the built-in defaults' allow-all** (for a caller other than the user
   and `local`); any allow rule of grants.json (with a resource pattern or a `when`) covers it as usual, a session's
   own grants still only narrow. It is generic (`grovy:address`, not `http.*`): a later `net.*` helper (DNS lookup,
   TCP reachability) gets the same default by naming the address it connects to. *Proposed:* the same shape for
   other "closed unless granted" resources if they come (a secrets folder, P-integration 2), as a declared list of
   restricted resource types rather than one constant.
2. **`local` counts as you for addresses (HC.2).** Per the spec ("allowed only to the user/local by default"). A
   `local` caller is any process of yours outside a session, which can reach those addresses itself anyway; a rule
   made by `local` acts as `local`. If you'd rather scripts asked too, drop `local` from `grants.ADDRESS_OPEN`.
3. **Two kinds of job in one plugin (HC.3).** `grovy.jobs("download")` beside `grovy.jobs("server")` in the http
   plugin would have shared `data_dir()/jobs.json` (each overwriting the other's records on save) and each swept the
   other's journals at start. *Fixed:* the first kind keeps `jobs.json` (existing records stay where they are), each
   other kind gets `data_dir()/jobs-NOUN/`; a second helper for the same noun is an error.
4. **A job can't keep its call (HC.4, = P6.7).** A download must authorize every hop and re-check its authority
   while it runs (`grovy.authorize(call, ...)`, `grovy.authorized(call)`), which needs the PluginCall in the job's
   thread. *Fixed* as proposed in P6.7: `jobs.new(call, args, progress, context=obj)` -> `ctx.context`, memory only
   (a restart ends the job anyway), dropped when it ends. http.server keeps its hand-over table (it also hands a
   bound socket that must exist before the call answers; moving it is a refactor for later).
5. **An ask mid-request (HC.5).** `grovy.authorize` never asks; a redirect to a URL or address an `ask` rule covers
   is refused (`denied`, `data.decision: "ask"`), saying to allow it in grants. The first URL's ask works (the
   dispatcher asks before the call runs). Same limitation as grovy:tree's.
6. **Cancel and revoke were late (HC.6, found in testing).** A download blocked in `read()` on a silent server only
   noticed `cancel` (or a revoked grant, or grovyd going) after its read timeout, 30 s by default. Shortening the
   socket timeout and retrying is unsafe with a buffered reader (http.client's makefile can lose bytes on a
   timeout). *Fixed:* a `Guard` thread per body checks every 0.25 s and shuts the socket down, which ends the read
   at once. Regression: `test_cancel_removes_the_partial_file` asserts the cancel lands within 5 s while the server
   is silent (it took 30 s before).
7. **Rendering an HTTP answer (HC.7).** A record with a header map fell back to the JSON-like `pretty()`, and a
   body's text was a quoted one-liner. *Added* to render.py, for every command: a nested record of short values is
   shown as `  name: value` lines under its key (a multi-line value one line each), and a string field whose schema
   says `format: "text"` (a new display hint, schema.FORMATS) is printed last as lines.
8. **`user_only_args` and false (HC.8).** `insecure: false` from a session is accepted (the dispatcher refuses only
   values other than null/false), which is the right outcome here; P6.6's "presence-based" description is slightly
   off: it is "truthy-based".
9. **Composition holes noted, not fixed**: a download into a served folder publishes it (as transfer, Integration 6);
   the client reaches public addresses from grovyd's machine even for a contained session (DESIGN "Known
   limitations"): deny `http.*` for such sessions.
10. **Deferred:** `net.*` helpers (DNS lookup, TCP port reachability) as read commands; cookies; Range/resume;
    HTTP/2; a CA bundle argument; streaming a request body that doesn't fit in memory; moving http.server's
    hand-over table to `context=`.

### Review round 2 fixes (branch `fix2-http`)

| # | finding | status |
|---|---|---|
| R2H.1 | revoking an address grant (or a redirect target's URL) didn't stop a body in flight | fixed: the guard re-checks the last hop's `grovy:address`/`http:url` with the call's |
| R2H.2 | `%61`, `%xx` case, `//`, `..%2f`, `..;/` stepped around deny rules | fixed: one percent-encoding, `//` collapsed, ambiguous paths refused; allow-lists documented as the reliable form |
| R2H.3 | `local` (any process outside a pane) is open for non-public addresses | kept (the terminal needs it); DESIGN says the default doesn't bind a session that can run programs |
| R2H.4 | this machine's own public addresses were `public` | fixed: an address a socket can bind to is `loopback` |
| R2H.5 | cancel unheard before the head; sessions' downloads queued yours; a dripping body never ended | fixed: guard from the lookup; `user_free`, `running_owner=2`; a speed floor and a total time |
| R2H.6 | deeply nested JSON failed the call | fixed: text only |
| R2H.7 | `::127.0.0.1`, `::ffff:0:127.0.0.1`, `fec0::/10` were public | fixed |
| R2H.8 | custom credential headers followed cross-origin redirects | fixed: a safe list only |
| R2H.9 | lookup threads piled up after timeouts | fixed: 16 at once |
| R2H.10 | Accept-Encoding sent twice; a long multibyte name over NAME_MAX; `jobs-NOUN` depended on creation order | fixed (`jobs.kind` remembers the kind in `data_dir()`) |

Second pass (branch `fix3-http`): a head dripped a byte at a time is cut (`HEAD_TIME_MAX`, a request's deadline);
lookups capped per caller (4) with yours uncounted; `.%00`, `..%3B` segments refused; a failure right after a pump
slot is reserved gives it back.

Not changed: an encoded slash (`%2F`) is refused outright, so an API naming things with it (GitLab's
`group%2Fproject`) needs its other form (a numeric id).

## Round 2: exec (branch `exec`)

`exec.new/get/list/stop/remove` (plugins/exec.py): a program as a job; the REPL's `!PROG`, the CLI's `--wait`.

**Why a plugin `exec` (noun `job`), not `taskmgr.process.new`.** taskmgr's `process` is a member of a session's
pane tree, named SESSION/PID@START and `in_session` (grants on that session, the cross-session ask); it vanishes when
the process exits. A program grovy runs is owned by a principal (you, `local`, a session, a hub's caller), has no
pane and no session for the user's or `local`'s, and outlives its process (record, output streams, exit status,
the result promise). Putting it in `taskmgr:process` would break that type's identity and grants; `exec.stop` is its
stop. Joining the two views is deferred (below).

### Fixed in grovy
- **A process id lost in a crash.** Jobs saved progress at most every 2 s, so a pid recorded right after starting
  could be lost with grovyd and the process orphaned. `ctx.progress_now(**f)` saves before returning.
- **No way to undo what an interrupted job left running.** Restart cleanup only knew partial files.
  `grovy.jobs(..., on_interrupted=)` runs once per job grovyd stopped under (exec kills its recorded process group,
  checked by boot id and start time, so a reused pid is never hit).
- **Nothing for a job's in-memory data** (the caller's call to read a stdin stream on its authority, env values that
  must not be saved or shown). `jobs.new(..., private=)` → `ctx.private`, never persisted, dropped at the end.
- **grovyd stopping on purpose told plugins nothing**, so a process a plugin started outlived it. `grovy.on("stop")`
  + `Plugins.stop()` in serve()'s cleanup (Apis closed first, so a job ending then isn't recorded as done).
- **Containment couldn't be asked.** `grovy.contained(caller)`: reads the sessions.json `launcher` field the `tup`
  branch writes (not on this base: until it merges no session has one); denies a session it can't look up, every
  session while `GROVY_CLAUDE` is set (a wrapper grovy can't see into), and another machine's session.
- **A session's program would be `local`** (bound by none of the session's own deny rules). `grovy.environ(caller)`
  gives it the session's GROVY_SESSION/GROVY_SOCK; grovyd's own pane variables are never inherited. (Advisory
  only: the program can unset them; see review round 2 below.)
- **Job histories hit hard caps.** A REPL running `!ls` 200 times (or ~166: 3 streams each against 500 per caller)
  would get "you have 200 jobs kept". `grovy.jobs(kept=)` evicts the oldest finished records (and, via
  `jobs.new(owned=)`, their extra streams) instead; exec keeps 100 per owner.
- **The CLI had no variadic argument.** The last positional, when a list of text, takes the rest of the line
  (`grovy exec new ls -l --color`); one JSON-list word still means that list (git.link.get's `names` too).
  `--wait` moved into parse_args, so it can't be taken from a program's own arguments.
- **`!ls` in the REPL** said "no shell escape" (the earlier decision); it now runs exec.new. Twig's `!x` is
  unchanged: a binding, a keyword, `_`, or a twig function followed by `(` stays twig.

### Open / worked around (cost named)
- **Peers don't attest containment.** A hub session's `exec.new --machine pc` is refused on pc (never a guess).
  Since review round 2 every forwarded caller but you is refused exec (full power), so this no longer matters for
  exec; a future command needing it: the hub refuses a contained caller itself and attests "not contained".

### Review round 2 (branch `fix2-exec`)
- **A program is `local`.** grovyd's child, in no pane: unsetting GROVY_SESSION/GROVY_SOCK made it `local`, past a
  session's own grants, the asks for acting on another session and the private-network block. Not fixable without
  telling a program from your terminal, so exec.new is `full_power` (registry.Command, grants.FULL_POWER): refused to
  another machine's callers, to a narrowed session unless its own grants name exec.new, and a session's rule asks.
  Docs now say an exec-capable session has your full power (env hiding, http.get's block aren't boundaries).
- **Containment didn't follow `starter`.** A contained session could session.new an uncontained child; now a
  session started by a contained (or unknown, or gone-and-unrecorded) one is contained, session.new records the
  starter's answer, and a session being restarted (`starting`) is refused until its entry is written.
- **`rest` was implicit.** Any last positional list of text swallowed options (`git link get s1 main --json`);
  now only a command defined with `rest=True` (exec.new) does, and grovy's options (`--machine`, `--wait`, `--yes`)
  are read only before that rest, in the CLI and the REPL.
- **Interrupted-job cleanup ran in setup()** (10 s): 11 groups ignoring TERM failed exec's load. Now TERM at load,
  one shared grace and the KILL on a thread after setup.
- **Round 3 (branch `fix3-exec`).** A narrowed session could start a child with a layer allowing exec.new (now
  `by_session`-tagged layers never count as yours; a session's rules need grants.json); a restart rebuilt the
  sessions.json entry without `aliases`, dropping grants.json sections under old names (now every other field is
  kept); lingering evicted streams filled the 500-per-caller cap (now out of the owner's share); a dead start's
  `starting` mark is cleared by reconcile; the leftover sweep re-checks a group before KILL.
- **History eviction** happened before the cap refusal, and removed streams possibly being read: now after the
  checks, and evicted handles linger an hour (Api objects' `.linger(seconds)`) instead.
- **taskmgr doesn't list exec's processes.** Needs an Api for processes grovy started (or a principal-owned process
  type); deferred.
- **An open stream's 100 MB cap counts every byte ever written**, though only the last 16 MB are kept: a chatty
  long-running program's output past 100 MB is read and dropped (counted, said, stream ends failed). A window-only
  cap for open streams would make output a true ring buffer.
- **Schema subset has no exclusiveMinimum** (time_limit uses minimum 0.01).
- **Terminal output is sanitized**: colours and `\r` progress bars show as `?` (untrusted output policy). An SGR
  allow-list is deferred.
- **Not followed:** a program that leaves its process group (setsid, daemonizing) escapes the job; a crash in the
  milliseconds between spawn and `progress_now` orphans it. Output streams expire with their TTL (a day) while the
  record stays 7 days. Closing the REPL's terminal doesn't stop a foreground program (no SIGHUP analog): it goes on
  as a job (`exec list`).
- **exit status mapping** (CLI `--wait`, REPL `failed`): the code; 128+N for signal N (exec.stop → 143); 124 for a time limit.

## Search: `search.find` (branch `search`)

What a multimodal search over every provider exposed in grovy's primitives (DESIGN.md, "Search").

### Fixed in grovy
1. **No deadline reached a command.** `registry.call` carries no deadline: a plugin's `call.deadline` was always
   now + 30 s, so `files.find` under a 5 s search budget walked for 25 s. Added `Caller.deadline` (None by default):
   `plugins.PluginCall` brings its deadline forward to it. Generic: any caller with less time can say so.
2. **A Callable had no place to say where it runs.** A hit from another machine needs one; `run` in the REPL refused
   anything but `{cmd, args}`. Callables may now carry `label` (for people) and `machine` in the REPL's `run`;
   search's hits from peers set `machine`. Rule actions and `grovy.key`/menu bindings don't read `machine` yet (open).
3. **"Changes nothing" and "watchable" are one flag (`read`).** `files.find` changes nothing but isn't `read` (a
   snapshot: nothing invalidates it). A provider is therefore defined as one that *looks* (not destructive, no
   handles), not as a read command. Open: a `pure` flag separate from `read` would say it directly (MCP's
   readOnlyHint is false for files.find today).

### Worked around (cost named)
4. **Plugin slots cap fan-out.** A caller other than you has 3 plugin slots (`plugins.OTHER_PER_CALLER`); a search
   that called every plugin provider at once got `unavailable` for the rest. It runs them 2 at a time for such
   callers (the third slot stays for what else the session does), and 3 at a time for you, across all of a caller's
   searches (`search.SLOTS`): before, one of your searches could hold all 8 plugin slots and the phone and sessions
   got 503. A provider waits for a slot within its budget, shortest deadline first; a slow one delays the others.
5. **No cancellation of a call in flight.** A provider past its budget is reported `timeout`, but its thread (and its
   plugin slot) runs on until it returns (up to 30 s). The page runs one search at a time (400 ms debounce; the
   latest words once the running one is done), but each search that runs still costs the server its full fan-out. A cancel token on `Call`
   (checked by `files.find`'s walk, `fns` budgets) would end them.
6. **Watch dependencies were fixed when the watch started** (`objects._deps` ran once per derived watch): a provider
   loaded later answered and said `live` but its changes never reached the watch. Fixed: a function `depends` is
   computed again at every recompute (`Objects._redepend`). Also: a command whose answer depends on the caller's
   folder (search.find) says so (`cwd_dependent`), and its watch key includes the folder.
7. **An ask can't be waited for in a fan-out.** Providers are called with `ask=False`: one the grants ask about is
   `denied` in `providers`; a hit whose open action would ask is hidden (its snippet would already show it).

### Open (decisions)
8. **Messages beyond memory.** `session.history.find` reads the in-memory history (600 events a session); older
   prompts and replies need `session.history.get --q`, which scans the whole event log (up to 50 MB) per session.
   An index (or a log per session) would let search reach them cheaply.
9. **Ranking across providers** is a shared 0..1 scale (`Query.match`, or a provider's own score): a provider that
   scores generously outranks others. Weighting per kind is a policy decision for the user.
