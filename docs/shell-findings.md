# Shell findings

Gaps, awkwardness and bugs in grovy's v2 primitives found while building the shell's utilities (the point of the
exercise: see the shell plan). Each says what was hit and what was done. Phase 2: `machine.*`.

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
