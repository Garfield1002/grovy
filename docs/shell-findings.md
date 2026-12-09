# Shell findings

Gaps, awkwardness and bugs in grovy's v2 primitives found while building the shell's utilities (the point of the
exercise: see the shell plan). Each says what was hit and what was done.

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
11. **Forwarded callers and `ask_sessions`.** On a peer a forwarded session is `peer:HUB/session:x`, outside every
    session there, so `ask_sessions` doesn't ask (as for `session.stop`), and the hub, seeing only `grovy:machine`
    for a `--machine` call, doesn't either: a hub session can stop any of the peer's session processes unless the
    peer's grants.json `"peers"` section says otherwise. Same as `session.stop` today; with finding 3 (routed plugin
    types) the hub could ask about the peer's session like it does for `pc:t1`.
12. **Testing on a shared tmux.** A scratch daemon's "private" tmux via `TMUX_TMPDIR` is ignored while `$TMUX` is
    set (tmux uses the current server's socket): the scratch sessions landed on the user's own tmux server, briefly
    (tagged with the scratch state dir, so the live grovyd ignored them; removed). CLAUDE.md's scratch recipe should
    say `env -u TMUX` (or `tmux -L`, which grovy's own tmux calls don't take).
