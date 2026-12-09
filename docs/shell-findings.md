# Shell stress test: findings

Gaps, awkwardness and bugs in grovy's v2 primitives that building the shell exposed. Each says what was hit, where,
and what was done: **fixed** (in grovy, on this branch), **worked around** (with the cost named), or **open** (a
decision for the user). (Phases' lists are merged here.)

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
4. **`grovy.fn` / `grovy.where`** copied verbatim from shell-p1 (same place in `plugins.py`) for `transfer.list
   --where`: the merge should take one copy.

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
13. **Rules → notification.** `notification.new` is on shell-p2; on this base the rule test's action is a test
    command (`test.send`). With p2 merged, the guide's example becomes
    `s => s == "done" ? [{cmd: "notification.new", args: {text: "copy done"}}] : []`.
14. **Copy and move have no verb.** `transfer.new` (noun `transfer`) avoided adding `copy` to `registry.VERBS`; a move
    across devices is a transfer then a `files.remove` (phase 3), composed by the caller.
