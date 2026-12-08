# grovy v2

The short version of the plan. The full design, with the reasoning behind each decision, is in
[`commands.md`](commands.md).

## Vision

grovy is becoming an **Emacs for AI**: a small core that you, and Claude on your behalf, reshape while it runs. v2
makes that the architecture rather than a direction:

* **Everything is a command.** Every action grovy can take is a named, typed, documented command. Buttons, menus,
  keys, the CLI, scripts, agents, other machines and a future TUI are all just ways of calling them.
* **Built for humans to interact with AI, not to constrain models.** As
  [Freehand](https://microsoft.github.io/FreeHand/) shows, the best harness decides the least: grovy describes what it
  offers and lets the model choose. What it protects is *your* role (your decisions), not a fence around the model.
* **Live by default.** State is something you watch, history is something you stream, actions are something you call.
  Extensions, widgets and pages stay current without polling or bespoke plumbing.
* **Programmable safely.** A small pure language, *twig*, lets anyone, including an agent or a peer, write filters,
  custom watchers and automations, because a twig can compute but never act.

## Why change

* **The same action is written four times** (≈30 HTTP routes, ≈30 CLI commands, ≈30 plugin routes, palette closures),
  and they drift. An agent can only do what the CLI happens to expose.
* **Live data is hand-plumbed** per feature: "session X changed" events plus re-fetching, separate live cards,
  separate downloads.
* **Authority is implicit.** Which route checks what is scattered; a session can read the token and act as you;
  calls to other machines run with their full token.
* **Context is spent up front**: about 450 tokens of widget guide in every session, whether used or not.

## What changes

| today | v2 |
|---|---|
| hand-written routes and CLI commands | one **registry**: `noun.verb` commands (`session.stop`, `github.pr.merge`) with JSON Schema arguments; CLI, HTTP, palette and Python/JS libraries generated from it |
| menus built from JS closures | menus, buttons and keys are **bindings** to commands; every command gets a form in the palette for free |
| everyone with the token is "you" | **principals** (you, each session, each plugin, each peer) identified by credential; Claude Code-style allow/ask/deny rules; permissive defaults; your decisions can never be granted away |
| "X changed" events, live cards, downloads | three primitives: **Watch** (lossy: "changed", read the current value), **Stream** (lossless bytes, read by offset; a file is a closed stream), **Promise** (a value that comes once, e.g. an answer) |
| permission requests, questions and confirmations as separate mechanisms | one **Promise/Resolver** pattern: only whoever holds the Resolver can answer, so a session can never answer its own permission request |
| `null` meaning "none", "unknown" or "failed" | **`Option`**, **`Known`** and **`Result`** as distinct types; "never guess state" enforced by the types |
| JS-only callbacks (`sessionGroup`) | **twig** pure functions: `tasks.filter(_.cpu > 50)`, runnable anywhere (daemon, page, peer) |
| — | **rules**: `rule(watch, fn)` for automations; the function returns actions as data, and grovy runs them with its creator's permissions |
| `WIDGET_GUIDE` in every session | a one- or two-line hint, plus `grovy help` on demand; widgets become a schema registry |

## How it works, briefly

* **Commands**: `@grovy.define("pr.merge", args={...}, doc=..., user_only=True)` in a plugin, `grovy.define(...)`
  for page-only commands, `grovy.call(name, args)` everywhere. Plugin names are prefixed automatically. Results are
  JSON; each frontend formats them. Six error codes (`invalid`, `not_found`, `denied`, `conflict`, `unavailable`,
  `failed`), with messages that teach the caller how to fix the call. The caller chooses the timeout.
* **Identity**: each session gets its own socket (its hooks use it too), and from phase 2 everything a session
  sends over it goes through the dispatcher. Inside a tups container, that socket is the only way out, so the rules
  are enforced; outside, they guard against accidents and prompt injection, and `DESIGN.md` says so plainly.
* **Consent is bound to what was shown**: an `ask` records the versions it displayed; on approval the call runs with
  them and grants are checked again, or it asks again.
* **Objects** are handles: unguessable, owned, revocable, encoded as `{"$watch": id}` etc. in JSON. A handle
  records its origin; using it needs possession *and* that origin still being authorised, so revoking a grant
  revokes every copy. Shared watch computations never cross principals unless the command says its result is the
  same for everyone. Watches expose a version `(epoch, n)`, so calls can be conditional (`if_version`, checked
  atomically with the change): compare-and-set instead of special cases. Across a restart, data survives,
  authority is re-derived from current rules, and pending consent is never carried over.
* **Types**: scalars, records, maps, lists, tuples (`.0`, `.1`), tagged unions and the handles. No user-defined
  generics, no inference.
* **twig** is an expression language that looks like JS/CEL (`=>`, `_`, `?.` and `??` over none/unknown/errors,
  `match`, `.bind`). The semantics are defined on a JSON S-expression core. It's parsed once (Python, in the
  daemon) and evaluated in Python and JS against a shared test suite. It's pure, deterministic, and always terminates
  (fuel, charged for everything it allocates). Its core is versioned, so stored functions keep working. In grant
  conditions, unknown or failed fails closed.
* **Rules** run as `rule:<id>` with their creator's current grants, at most once: a run interrupted by a crash is
  reported `uncertain`, never silently repeated. Watch rules can miss transient states; `rule(stream, fn)` sees
  every record.
* **Other machines**: a call is routed by its arguments (`pc:t1`), checked on both sides with the caller's full,
  hub-attested identity, and never reaches a peer with more authority than its caller had. Remote handles are
  proxied, never forwarded raw.

## Phases

Each on its own branch, reviewed, leaving grovy fully working; old routes and CLI verbs stay as aliases.

1. **Registry**: dispatcher, schema validator, `/api/cmd`, `grovy help`, `grovy call`; first slice of `session.*`
   and `page.*`.
2. **Identity and grants**: per-session sockets, principals, rules, `ask` on the phone; session traffic all through
   the dispatcher; tups mounts only its socket.
3. **Objects**: Watch/Cell, Stream/Writer, Promise/Resolver; live cards and downloads move onto them.
4. **Page**: palette and menus generated from the registry; pins move to the daemon.
5. **Plugins**: git, github, worktrees, doc and overleaf move to `define`.
6. **twig and rules.**
7. **The rest**: remaining routes, peer forwarding, the short SessionStart hint, the widget registry, optional
   `grovy mcp`.

Later: delegation (handing on a subset of your authority), a TUI, calls from peers to the hub.
