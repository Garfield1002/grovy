# Proposal: a stream argument from another machine is read here

*Status: proposed, not approved. For the user to decide. Today's behaviour and the frontend-composed copy that works
around it are in DESIGN.md ("Copying between machines").*

## Today

`peercmds.route` sends a call to the machine its arguments name. A `grovy:stream` (or `grovy:promise`) argument that
is a hub proxy of a peer's handle names that peer, so `files.new ~/x --from H` (H from pc) writes `~/x` **on pc**, and
`files.new ~/x --from H --machine mac` is refused (two machines). No single command moves bytes between machines:
the caller pumps `stream.get` (from pc) → `stream.send` (to mac), and that pump dies with the caller (`grovylib/xcopy.py`).

## The change

For a command that is not `stream.*`/`promise.*` itself, a stream argument from another machine **no longer claims a
machine**. The call runs where its other arguments (or `--machine`) say; the stream handle is passed there as a handle
that machine can read:

* **Hub → peer** (`files.new --machine pc --from H_local`): the hub makes a relay stream on pc (`stream.new {open}`
  there, as the caller) and pumps `H_local` into it, read on the caller's authority; pc's command gets the relay's id.
* **Peer → hub** (`files.new ~/x --from H_pc`): the hub's command reads `H_pc` through the proxy it already has
  (`stream.get`, forwarded as the caller's attested identity), as any local stream.
* **Peer → peer**: both of the above, the bytes passing through the hub (as today's frontend copy does).
* Unchanged: `stream.get/send/finish/remove` on a proxied handle still go to its machine; two *non-stream* arguments
  naming two machines are still `invalid`.

## Authority

No new authority. Every read of the source is a `stream.get` the hub makes **as the caller** (the attested principal
the peer already accepts for forwarded calls), re-checking the handle's origin there as today; every write on the
destination is a command the caller could have made itself. Grants see: on the hub, the command with
`("grovy:machine", m)` for the machine it runs on (always added since phase 7) plus the stream as a resource; on the
source peer, `stream.get` by `peer:HUB/CALLER`; on the destination, the command as forwarded. What changes is
*who pumps*: grovyd on the caller's behalf, for as long as the command runs, instead of the caller's process.

## What it helps

`files.new {from}` and `transfer.new` (a `from` stream, or a remote tree as a job), so copies become jobs that survive
the frontend (watchable, cancellable, a promise), and the phone can copy between machines with one command. Any
future command taking content (an upload into a session, `http.request.send {body}`) gets it for free.

## What it breaks or complicates

* **Behaviour change** for today's `files.new --from H_pc` without `--machine`: it writes *here* instead of on pc.
  (Arguably what a reader expects; still a change.)
* The hub carries the bytes (bandwidth, its 1 GB stream disk) and holds a pump per call; the 30 s plugin deadline
  bounds a `files.new`, so big content needs `transfer.new` to accept a stream.
* A failure has two sides (the relay and the command): errors must say which machine failed.
* A watch's map, rules and `run` must apply the same rule, or a Callable behaves differently in each.
* The "one call, one machine" rule in commands.md §8 gains an exception to document and test (conformance).

## Alternatives

1. **Keep the frontend pump** (today): no protocol change; copies aren't jobs and die with the frontend.
2. **Peer → hub pull**: the destination reads the source stream itself, given a ticket. Needs peer-to-peer links the
   design doesn't have (peers only know the hub) or a hub-side read endpoint: the same authority as the proposal,
   with more moving parts.
3. **An explicit relay command**, `stream.relay {stream, machine}` → a handle on that machine fed by the hub (a small
   job). Routing stays as it is; the caller composes `stream.relay` then `files.new --from`. Explicit, one new core
   command, no behaviour change; two calls instead of one, and the relay's lifetime is the caller's to manage.

## Recommendation

Alternative 3 first: it gives daemon-side copies (surviving the frontend) without changing what any existing call
means, and the routing change can follow later as sugar over it if the two-call form proves awkward.
