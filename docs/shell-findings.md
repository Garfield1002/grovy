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
6. **A plugin can't tell whether a key is watched.** `files.list` needs to poll only folders someone watches; the
   Api has `invalidate` but no "is `files:/x` subscribed" nor a subscribe/unsubscribe hook. The poller tracks
   folders listed in the last 10 minutes and invalidates quiet ones every 5 minutes so a live watch's recompute
   keeps them tracked (`plugins/files.py` `poll`). Cost: a recompute per watched quiet folder every 5 minutes, and an
   unwatched folder polled up to 10 minutes. Suggest `grovy.watched(key)` or `grovy.on("watch", fn(keys, live))`.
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
