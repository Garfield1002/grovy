# Shell stress test: findings

Gaps, awkwardness and bugs in grovy's v2 primitives that building the shell exposed (`grovy twig` REPL, the
`files` plugin). Each says what was hit, where, and what was done: **fixed** (in grovy, on this branch), **worked
around** (in the shell or plugin, with the cost named), or **open** (a decision for the user).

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
   REPL now writes a stream handle in a command's words as its id. A Callable built in twig (`{cmd: "files.new",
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
   replace (destroy) what is there but aren't marked; there is `user_only_args`, no `destructive_args`. Left unmarked
   (they replace only when you say so).
10. **move/copy aren't verbs.** `files.rename` moves (any path on one file system), so no `files.move`; copying is
    `transfer.new` (phase 4). No registry change.

### Open (decisions)

11. **Should `files.remove` by a caller other than you ask by default?** Defaults are permissive ("grovy protects the
    user's decisions, not a fence around Claude"), and Claude Code's own permissions already gate `rm`, but a session
    reaching `files.remove` through grovy is not gated by them. Not decided; today it is allowed like every command,
    and a grant can say `{"ask": ["files.remove"]}` (which now binds the OK to the entry shown).
12. **A peer stream as `from` writes on the peer.** A hub proxy of a peer's stream routes the whole call to that peer
    (peercmds.route), so `files new ~/x --from $peer_handle` without `--machine` makes `~/x` *there*. Consistent with
    today's rule and with the open proposal ("a stream argument from another machine is read here") it would change.
13. **Recursive remove doesn't tell a bind mount apart** (same device): it crosses it. Telling would need
    `/proc/self/mountinfo` (mount IDs); a mount point given as the path itself is refused (`conflict`).
14. **Not reproduced:** once, a REPL `watch … | _.map(_.name)` said "a read command" for a known command; the same
    line then worked every time. `Repl.find_command` turned a failing `command.list` into "no such command" for this
    machine, so a transient error there read like that. *Fixed:* a NOUN VERB line whose command list can't be had
    says why (tested); the transient error itself is unexplained.
