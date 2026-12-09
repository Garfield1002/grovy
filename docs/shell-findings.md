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
