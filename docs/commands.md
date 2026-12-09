# Everything is a command: design

Status: **design agreed** (grill of 2026-12-08); **phases 1, 2, 3, 4, 5, 6a and 6b implemented** (see `DESIGN.md` →
"Commands", "Objects", "The page layer", "Plugin commands", "twig" and "twig in grovy"; phase 2 without the tups part,
which lives on its own branch; the live-card migration still to do; `grovy.download` stays on its own path (see "Plugin
commands"). 6b: function arguments (`where`), derived watches with map/filter/zip/every, grant conditions,
notifications as records, rules, consent bound to versions; decided there: a rule never runs a user-only command even
when you made it, and Callables are `{cmd, args}` records, not twig values). Phase 7c is in (`DESIGN.md` → "The rest
(phase 7c)": the older routes' actions as commands, the older CLI verbs through them, the plugins' interactive forms;
`session.cancel` is Interrupt, `issue.set {rebase}` the rebase; live cards still on their path); the rest of phase 7
(peer forwarding, the SessionStart hint, the widget registry, `grovy mcp`) is on its own branches.
Each phase moves its part into `DESIGN.md` as it
lands; this file is the plan and the reasoning. Open points are marked **Open**.

## Why

grovy is turning into an Emacs for AI: a small core, features as extensions on a public API, and a user (often Claude,
on their behalf) who reshapes it while it runs. What makes Emacs work is not Lisp syntax but that **every action is a
named, documented, callable function**, and keys, menus and buttons are only bindings to it. Today grovy writes the
same action three or four times (≈30 HTTP routes in `grovyd.py`, ≈30 CLI `cmd_*`, ≈30 plugin routes, palette closures
in `index.html`) and they drift. One registry makes the CLI, the page, a future TUI and agents all "just a frontend".

## Principles

1. **grovy is for humans to interact with AI, not to constrain the models.** Following
   [Freehand](https://microsoft.github.io/FreeHand/) ("the best harness is the one that decides the least"): describe,
   don't prescribe; no preset decisions made before the model has seen the task; the caller picks timeouts; defaults
   are permissive. What grovy protects is **the human's role** (their decisions), not a fence around the model.
2. **Never guess state.** Prefer `unknown` to inference; the type system carries this (`Known<T>`).
3. **Consent applies at the moment it's given.** Nothing that is consent survives a later state or a restart.
4. **Grow, don't change.** Names, schemas and APIs only gain optional parts.
5. **Standard library only**, no build step; one implementation where possible (one twig parser, in Python).

## 1. Commands

### Naming

* Lowercase, dotted, **noun first, verb last**: `session.stop`, `page.remove`, `github.pr.list`. On the CLI the dots
  are words: `grovy session stop t1`. Today's `grovy ls/new/kill/…` stay as aliases.
* Core owns the top-level nouns `session page permission prompt issue project machine extension plugin theme model
  rule stream grovy widget search`. **A plugin's or extension's names are forced to start with its own name** (`git.pull`,
  `voice.toggle`): no collisions, and the name says where the code lives. Built-in plugins follow the same rule.
* **Approved verbs** (PowerShell's idea): `list get new remove set rename start stop restart resume send answer cancel
  finish open find` (`open`: page-only; `find`: everything below something, paged: `files.find`). `remove`, never `delete`/`rm`; `stop`, not `kill`. A test fails on a core command
  with another verb; a plugin with one loads, with a warning in the log and `plugin.list`. A remote's own verbs
  `pull push fetch merge` (git, GitHub, Overleaf: no approved word fits) are accepted from plugins without one.
* Events/notifications are not commands (see watch/stream below).

### Two layers

* **Daemon commands are the functions**: JSON arguments in, JSON result out, non-interactive, callable from anywhere
  (CLI, Python, page, agents, TUI, peers). The only layer with authority.
* **Page commands** (`grovy.define` in JS) are page-only: open a sheet, search, switch theme. In the palette and
  bindable to keys; invisible to the CLI and agents.
* **Every daemon command is interactive in the page automatically**: the palette builds a form from its schema
  (pickers for domain types), and asks first if it is `destructive`. A page extension may replace that form with
  `grovy.interactive(name, fn)` (e.g. inline rename) without redefining the command.
* Menu items, buttons, palette entries and keys are **bindings** = Callables (`{cmd, args}`); hand-written
  `act("kill")` paths go away.
* Page state a CLI/agent should reach moves to the daemon: **pins** first.

### Defining and calling

The same verbs everywhere (`defun`/`funcall`):

```python
@grovy.define("pr.merge",                        # → github.pr.merge
    args={"pr": {"$ref": "github:pr"},
          "method": {"enum": ["merge", "squash", "rebase"], "default": "squash"}},
    doc="Merge a pull request on GitHub.",
    user_only=True, destructive=True)
def merge(call):     # call.args (validated, defaults filled), call.caller, call.session, call.deadline
    raise grovy.Error("conflict", "checks are still running", {"checks": pending})   # or return a JSON value

grovy.type("pr", schema={...}, resolve=fn, complete=fn)      # domain type github:pr
```

```js
grovy.define("toggle", run, {doc, args})                    // page command voice.toggle
grovy.interactive("session.rename", async args => ...)     // custom form for a daemon command
await grovy.call("github.pr.merge", {pr: 12})               // through the dispatcher, as the user
```

Python library: `grovy.call("session.list")`. CLI: `grovy session list`, `grovy call NAME '{json}'`, `--json`.
`route()` stays for what is not a command (raw uploads, legacy); the old untyped `command()` / `grovy x NAME` stays
(stable API). Not `command` for the new thing: the plugin API already uses that word.

### Arguments

* **One JSON object of named fields**, on every surface.
* Schema: a **JSON Schema subset**, validated by our own small validator: `type`, `enum`, `const`, `required`,
  `default`, `description`, `minimum`/`maximum`, `maxLength`, `items`, `prefixItems` (tuples),
  `additionalProperties` (maps), and **one union form: tagged `oneOf`** (each branch has a `const` discriminator).
  `format` is a display hint only, for a result's numbers: `bytes`, `time` (seconds since the epoch), `duration`
  (seconds); never validated against, an unknown value refused when the command is defined.
  No `pattern` (plugin regexes are a ReDoS risk), no untagged unions, no `$ref` except to named domain types.
  JSON Schema because MCP and the Claude API describe tool inputs with it.
* **Domain types** = resource references (`Ref<T>`): core `session machine project path page issue stream`; plugins
  add their own (`github:pr`, `taskmgr:process`). Each has a schema, a resolver (validation, `pc:` routing, path
  canonicalisation: realpath before any grant check) and a completion source (`/api/cmd/complete?type=`).
* Frontends degrade gracefully: top-level scalars and domain types get real widgets; anything nested gets a JSON box
  (palette) or `--field '{…}'` / `--field @file.json` (CLI). No frontend ever refuses a command.

### Results and errors

* A result is a JSON value; `returns` schema optional (docs; validated in tests/dev mode). **Frontends format**,
  commands never return preformatted text (PowerShell's object pipeline): the CLI, `grovy watch` and the REPL share
  one renderer (`grovylib/render.py`): lists of records as tables (`columns` hint), records as `key  value` lines,
  numbers by the result schema's `format` hints, scalars as-is, else indented JSON-like text; `--json` always raw.
* Errors: `{"error": {"code", "message", "data"?}}`, codes and CLI exit codes:
  `invalid` 2 · `not_found` 3 · `denied` 4 · `conflict` 5 (wrong state, e.g. not hook-confirmed idle: how "never
  guess state" reaches callers; `data` carries the current state) · `unavailable` 6 (machine/peer/plugin down) ·
  `failed` 1. `message` is human-readable. Commands may declare the shape of each error's `data`.
* **Errors teach**: `invalid` includes the relevant schema part, `not_found` suggests near names. Cheaper than
  front-loading docs into context.
* **Timeouts are the caller's** (`--timeout`); a command declares a maximum only where something real limits it.
  `--detach` returns a job (below) instead of waiting. An `ask` blocks until answered or the caller's timeout
  (→ `denied`).
* A command does not emit notifications itself: the `Store` change it causes invalidates watches.
* **Read commands** are declared `read=True`, with the invalidation keys they depend on (`depends=`). Only read
  commands can be watched or recomputed. A read command must not mutate: in tests and dev mode a `Store` mutation
  under a read call raises. A read command may declare `caller_independent=True` when its result does not depend on
  who asks (see shared watches).
* **Results are validated at the boundary, always** for plugin commands (core ones in tests and dev mode): a
  malformed result becomes `failed: plugin X returned …`. twig and derived watches rely on declared result types.

### Schema evolution

Add optional arguments and result fields; never remove or rename. A breaking change gets a new name. The same rule
covers everything that is persisted or shared: schemas, plugin contracts, persisted handles, and twig (see
*Compatibility*, §5).

## 2. Authority

* **Principals**, identified by the credential presented, never by what they claim: `user` (phone/browser cookie
  only; decided in phase 2: the main socket is never the user, since a session's command easily runs outside every
  pane via `tmux new -d`, `systemd-run` or cron; there it is the session found by pane ancestry, else `local`), `session:<id>` (**its own socket**, `$STATE/s/<id>.sock`; the
  session's hooks move to it too, so a session can no longer send hook events for another), `plugin:<name>`
  (in-process), `peer:<name>`. Sessions started before per-session sockets are recognised on the shared socket by
  `SO_PEERCRED` + pane ancestry, **never as `user`**, until ⋯ → Update session.
* **Grants**: rules over `command(resource)` with `allow` / `ask` / `deny`, in Claude Code's permission syntax (kept
  simple on purpose). Resources come from domain-type arguments: `session.stop {"session":"t2"}` checks
  `session.stop(t2)`; `self` = the caller's session; paths by glob (`files.remove(~/dev/**)`) after
  canonicalisation. Deny > ask > allow. Watching a read command needs the grant for that command.
* **Defaults are permissive**: a session may do everything except the **never-grantable** set. `ask`/`deny` are
  opt-in: for a contained session (tups, an untrusted repo) or a rule the user writes.
* **Never-grantable** (no grant file can express them): answering permissions, prompt force, `plugin.enable`,
  editing grants, the login link, plus commands a plugin marks `user_only` (e.g. GitHub merge: "Claude drafts, the
  user posts"), and any path in **grovy's own folders** (its settings and state: grants.json, plugins, the login
  token; `grovylib/protect.py`), or a folder holding them as a tree, for every command. With Promise/Resolver (below) most of this becomes structural: a session can't answer its own
  permission request because it **never holds the Resolver**.
* **A call naming several resources** checks every domain-type argument: any deny → deny; any ask → **one** ask
  listing them all; otherwise allow.
* `ask` holds the call and asks on the phone, like a permission request; the answer covers that one call only.
  **Consent is bound to what was shown**: the ask records the versions of the resources it displayed; on approval the
  call runs with those versions (`if_version`) and **grants are checked again**. If either changed: `conflict`, and
  it asks again.
* **Commands and handles compose by one rule.** Commands are principal-based (grants); handles are possession-based.
  A handle records its **origin** (principal, command, resource that created it). Access needs possession **and** the
  origin still being authorised, re-checked lazily on each access. Passing a handle on is delegation on the
  creator's authority; revoking the creator's grant revokes every copy. A handle never carries more than its creator
  had, now.
* **Legacy paths are not a bypass.** From phase 2, every socket operation from a *session* principal goes through
  the dispatcher (migrated ones as commands, unmigrated ones on an explicit list). HTTP routes need the user's login
  cookie, so for sessions the socket is the boundary (plus the same-UID limit below).
* `destructive` is a UX hint (the page asks "are you sure?", even for the user), not authorization.
* Sources: core defaults per class → `~/.config/grovy/grants.json` → per session at `session.new` (New session
  sheet, `--allow/--ask`).
* **Delegation** (attenuation: hand a sub-session or holder at most what you have) comes later; nothing may rule it
  out. Bound Callables are the natural vehicle.
* **Honest limit** (in `DESIGN.md`): outside a container, a session runs as the user's UID and can read
  `$STATE/token`; these rules stop accidents and prompt injection through the normal path, not code running as that
  UID (Claude Code's permission prompts are that boundary). **Inside tups** they are enforced: the launcher mounts
  only the session's own socket, not the state folder (today it mounts the whole folder, token included). The CLI no
  longer needs the token file; `grovy url` gets it over the socket as a user-only command.

## 3. Objects

Data over time, each with a read facet (shareable) and a write facet (the capability to change it):

| over time | read | write | examples |
|---|---|---|---|
| many values, latest wins (lossy) | **Watch&lt;T&gt;** | **Cell&lt;T&gt;** | session state, progress, context % |
| one value, later | **Promise&lt;T&gt;** | **Resolver&lt;T&gt;** | a detached job's result; a question awaiting an answer |
| append-only, lossless | **Stream** | **Writer** | logs, transcript, notifications, files, uploads |

Plus **Ref&lt;T&gt;** (a resource reference: the domain types) and **Callable&lt;Args, T&gt;** (a command with some
arguments bound: a capability to do exactly that).

**State is watched, history is streamed, actions are called.**

### Watch

* A pointer to mutable data that **only says "changed"**. It never describes the change: the consumer reads the
  current value (for a small value the transport may inline it; an optimisation, not the meaning). Ten changes while
  you weren't looking are one "changed". History, if you want it, is yours to keep.
* State is just `Watch<State>`. After a reconnect the first message is "changed": re-read, always correct (no
  separate resync concept).
* Made two ways: a **cell** (`w = grovy.cell(v)`, `w.set(v)`: a plugin pushes) or **derived** from a read command
  (`watch(session.get {...})`, recomputed on internal invalidation: a read command declares what it depends on;
  `Store` changes and `grovy.invalidate(...)` invalidate those keys). The dispatcher coalesces, notifies only when
  the value actually changed (hash), and rate-limits with a minimum interval the caller may choose.
* **Sharing never crosses principals by default**: one computation is shared between watchers with the same command,
  arguments **and principal**; across principals only for read commands declared `caller_independent`. Subscribing
  checks the grant; a grant change re-checks every live subscription: one that is no longer allowed gets a last
  "changed", and reading it gives `denied`.
* **The version is exposed**, so calls can be conditional: `session.send {session, text, if_version: 42}` →
  `conflict` if the state moved. "Typing needs a hook-confirmed idle state" and "consent applies at the moment it's
  given" become compare-and-set.
* `if_version` is checked **in the same `Store.lock` critical section as the mutation**: atomic with respect to
  grovy's state. A command whose effect is outside grovy (typing into tmux) re-checks before every step (today's
  `_still_safe`, generalised).
* A version is **`(epoch, n)`**; the epoch changes at every daemon start, so an `if_version` from before a restart is
  always a `conflict`.
* Watches are handles: returned by commands, embedded in values, passed on. A widget whose data is a
  `Watch<Widget>` is a live widget (today's live cards: `grovy.show(...).update()`, `Live`, `liveNode`). Handing a
  **read-only watch to a sandboxed page** through the bridge would give live pages without `connect-src`; it touches
  the page sandbox, so only with the user's agreement.
* Watches compose: `map`, `filter`, `zip` (`Watch<[A, B]>`, changes when either does).

### Stream

* **One byte primitive; a blob is a stream that has ended.** State `open | closed | failed(error)`, `type`, `name`,
  `size` once known. Producers often don't know in advance whether output is finite: one consumer path for both.
* **Offset-addressed reads**: `read(h, from=N)`. Following = `Watch<Stream>` ("the stream changed": look at its
  length and state) + read from *your* offset; a reader that disconnects resumes losslessly.
* Bounded retention, explicit: closed streams on disk until their TTL; open ones keep a window (e.g. 16 MB); reading
  before it → `gone` with the earliest offset. Never silent loss.
* Made from a **path** (served from disk, not copied: today's `grovy.download`). A path-backed stream is **the
  original bytes or nothing**: it records inode, size and mtime at creation, and any change makes reads fail with
  `conflict`; it is never silently "the current file". Or from **bytes** (`grovy stream new FILE`, or a pipe:
  `make | grovy stream new --name build.log`, open until the pipe
  ends; this is how a tups-contained session hands over files), or by a plugin (`s = grovy.stream(...)`,
  `s.write()`, `s.close()`).
* Creator gets a **Writer** and a read handle; only the read handle is passed around. Handles are unguessable;
  access is possession plus a still-authorised origin (§2); creating one checks the creator's grants.
* Transports: `GET /api/stream/ID?from=N` (never rendered, today's download rules), the socket,
  `for chunk in grovy.read(h)`, `grovy stream get H > out`, argument type `grovy:stream`. Size limit: today's upload
  limit (100 MB).
* Absorbs downloads, uploads, `grovy x share`, large results, `grovy tail` cards (open stream + `log` widget),
  process output. Occurrences that are history (needs-you/finished/failed notifications) are a **stream of JSON
  records**: the push plugin follows it from its last offset and misses nothing across restarts.

### Promise / Resolver

Everything "pending until someone answers" is one mechanism: permission requests, `AskUserQuestion`, `ask` grants,
queued prompts (pending until delivered), choices widgets, issue confirmations. A Resolver can `resolve(v)` or
`reject(error)`, once. Who holds the Resolver is who may answer.

Considered and set aside for now: treating `Promise<T>` as a type alias for `Watch<Pending | Settled(Result<T>)>` with
`Resolver` as a write-once Cell (the read side really is that). Promise stays a first-class object.

A **job** (`--detach`) is composed, not primitive: `{state: Watch<JobState>, output: Stream, result: Promise<T>,
cancel: Callable}`.

### Callable

A command plus bound arguments, as data: `{cmd: "session.stop", args: {session: "t1"}}`. Menu items, buttons,
palette entries, key bindings, choices options, rule actions. Partial application: `session.send.bind({session:
"t1"})` → `Callable<{text}, …>`. A stored Callable is a description, **re-checked against grants on every call**.

### All handles

* An owner and a lifetime (tied to a resource, or owner + TTL); **revocable** (caretaker pattern); an **origin**
  re-checked on access (§2).
* One encoding inside JSON: `{"$watch"|"$promise"|"$stream"|"$ref"|"$call": id}`, recognised by every frontend.
* Ids are stable for anything that survives a restart.

### Persistence across a daemon restart

**Data survives; authority is re-derived from current grants; consent never survives.**

| object | after a restart |
|---|---|
| Ref | survives (re-resolves, or `not_found`) |
| Stream, closed | survives until its TTL |
| Stream, open | readers keep what was written; marked failed (`interrupted`) if its Writer was the old daemon; an outside Writer reconnects and continues from its offset |
| Watch, derived | rebuilt from its source; watchers get "changed" |
| Cell | lost, unless created `persistent: true` (e.g. plugin settings) |
| Promise / Resolver | **pending ones rejected** (`failed: interrupted`): a permission, `ask` or question is asked again |
| Callable, Fn | survive as data; Callables re-checked on every call |
| Rule | survives; re-authorised at start-up; disabled if its owner is gone. A run that had started but not finished is **not re-run**: logged `uncertain`, the user notified (§6) |
| Watch version | new epoch: old versions never match |
| Grants | survive (a file) |

## 4. Types

* **Scalars, records** (JSON objects with fixed fields), **maps** (`Map<String, T>`), **lists**, **tuples** (records
  with fields `0`, `1`, …: `p.0`; encoded as JSON arrays, `prefixItems`), **tagged unions** (the only sum form),
  and the parameterised **handles** above, including `Fn<A, B>`.
* `Option<T>` (`T | None`: absent, and we know it), `Known<T>` (`T | Unknown{reason, since?}`: we don't know right
  now), `Result<T, E>` (implicit at the call boundary; explicit in Promises and inside values, e.g. one folder of a
  batch failing). `Known<Option<Branch>>` = unknown / no branch / branch X; `null` is no longer overloaded.
  The three are **distinct types** (decided): keeping them apart is what lets `?.` preserve the reason.
* **Attenuation is the only subtyping**: `Cell<T>` → `Watch<T>`, `Resolver<T>` → `Promise<T>`, `Writer` →
  `Stream`.
* **Not**: user-defined generics, inference, structural subtyping beyond attenuation, recursive types.
* Checking only at boundaries: the dispatcher validates arguments always, plugin results always, core results in
  tests/dev mode. TypedDict/JSDoc stubs can be generated later.

## 5. twig: pure functions

First-class pure functions (filters, custom watchers, grant conditions, portable UI logic) must run anywhere (daemon,
page, peer, CLI) and be safe to accept from anyone: grovy never evaluates Python or JS sent by a principal. So grovy
has a small pure expression language, **twig**.

### Syntax (what people and agents write)

```
t => t.state == "running" && t.cpu > 50
_.cpu > 50                                     // _ : the implicit first argument
tasks.filter(_.cpu > 50).sort_by(t => -t.cpu).take(5)
s => s.context.used ?? 0 > 90
{name: s.name, busy: s.state != "idle"}
zip(names, cpus).map(([n, c]) => n + ": " + str(c))
match r { ok(v) => v.cpu, err(e) => -1, unknown => 0, none => 0 }
let over = threshold.bind(50); tasks.filter(over)
```

* Expression-only (`let … ; expr` at most): no statements, assignment or loops.
* `_` is **syntactic** (Scala's placeholder rule, no help from the type checker): it expands at the innermost
  enclosing place that takes a **function** (a built-in's function parameter, an applied function's argument, an
  applied right side of `|>`), or over the whole expression. Value arguments are transparent:
  `xs.filter(len(_.name) > 3)` filters on each element. `_.tasks.filter(_.cpu > 50)` =
  `s => s.tasks.filter(t => t.cpu > 50)`. A `_` inside an explicit lambda's body or a `let` value is a parse error:
  name the outer value instead. (Exact rule: `DESIGN.md` → "twig".)
* `?.` and `??` treat **every** "no usable value" alike: `None`, `Unknown{…}`, `Err{…}`. `?.` **propagates the
  reason** (an Unknown stays Unknown, an Err keeps its error); `??` is where you deliberately collapse to a default;
  `match` / `is err|unknown|none` when you care which.
* A `match` has one arm per kind at most, `_` last; an `is` lists each kind once (an arm that can never be taken
  is a parse error).
* **Partial application is explicit**, not automatic currying (a forgotten argument must not travel on as a function
  value): `_` for the common case, `f.bind(a)` (`Fn<A, B, C>` → `Fn<B, C>`), and for commands, binding record fields
  (`session.send.bind({session: "t1"})`). Pure functions and commands compose the same way.
* Destructuring of tuples and records in parameters. Lexer: after a member `.`, only an integer (`t.0.1` is two
  fields, not `0.1`).

### Core and implementation

* The **semantics are defined on the core**: JSON S-expressions, `["fn", ["t"], ["and", ["==", [".", "t", "state"],
  ["lit", "running"]], …]]` (as built: a bare string is a variable, a string literal is `["lit", …]`; the full list
  of forms is in `DESIGN.md` → "twig"). The text syntax desugars to it; the core is what is checked, stored and shipped.
* **One parser, in Python, in the daemon.** The page/TUI/peers get the core and only need an **evaluator** (Python
  and JS; realistically 600–1000 lines each with sum types, errors and accounting) with a **shared JSON conformance
  suite** both test suites run. The page's editor validates
  through `fn.check` on the daemon. A printer turns core back into text; both the source as written and the core are
  stored.
* Where a schema expects `Fn<A, B>`, a string is source (compiled at the boundary), an array is core:
  `grovy task list --where '_.cpu > 50'`.
* **Typed**: checked against the input schema before running (a misspelt field is `invalid`, with a position).
* **Pure and total**: no effects; deterministic (no clock or randomness: time is an argument); no recursion,
  iteration only over finite input; a **fuel** budget. Runtime failures (division by zero, index, fuel) are `Err`
  values, so `Fn<A, B>` returns `Result<B>`. Regex only with linear-time matching.
* **Fuel charges for what is produced, not just for steps**: every element or record allocated, `sort` at n·log n,
  strings by length; plus a hard cap on the size of any value. `items.flat_map(x => items.map(y => [x, y]))` over
  10,000 items runs out of fuel long before its 100 M pairs.
* **In grant conditions twig fails closed**: a condition must give `Known<Bool>`; `Unknown` or `Err` means an allow
  rule does not match and a deny rule does. `??` is allowed there (the author picks the default explicitly) but
  linted.
* Semantics copied from CEL where we're unsure (overflow, cross-type equality, missing fields).
* `grovy twig '_.state' --on session.get t1`: a REPL against live data.

### Compatibility

The core carries a version: `["twig", 1, <expr>]`. Stored functions and rules keep the version they were written in;
evaluators support every published version, or migrate stored ones at load (logged). Built-ins are only ever added.

### Standard library (starting set)

| group | |
|---|---|
| lists | `map filter reduce sort_by take drop zip flat_map any all count sum min max group_by unique` |
| records, maps | field access, `keys values entries merge pick omit` |
| strings | `+ len lower upper split join contains starts_with ends_with replace`, linear-time `matches` |
| numbers | arithmetic, `round floor ceil abs clamp` |
| time | `now` passed in; `duration`, comparisons |
| sum types | `?. ?? match is` |
| functions | `bind`, `\|>` |
| watches | `map filter zip` on `Watch<T>`, evaluated server-side; `time.every("5m")` is a `Watch<Time>` |

Streams don't zip (pairing two lossless sequences buffers without bound); merging them is a later, separate op.

### What first-class functions give

* **Derived watches on the server** that notify only when their output changes:
  `zip(session.get("t1"), github.pr.get(12)) |> ([s, pr]) => s.state == "idle" && pr.checks == "success"`.
* **Higher-order commands**: `task.list {where}`, `files.list {where, sort_by}`: filtering next to the data.
* **Grant conditions**: `allow: session.send(self) when …`.
* **Portable UI logic**: `sessionGroup` as a twig, so page, TUI and CLI group sessions alike.

## 6. Rules: effects as data

A twig can't do anything; it may **return Callables as data** (Elm's `Cmd`), which the runtime runs under the
creator's grants. Automation is one primitive:

```
rule(watch: Watch<T>, fn: Fn<T, [Callable]>)

rule(session.get("t1") |> _.context.used ?? 0 > 90,
     over => over ? [push.notify.bind({text: "t1 is at 90%"})] : [])
```

* Runs `fn` on the current value at each "changed" (lossy, like everything watched). Edges are free: a derived watch
  notifies only when its output changes. **A watch rule can miss transient states** (A → B → A between two
  recomputations): it is not an event handler, and the docs say so.
* **`rule(stream, fn)`** is the reliable form, over a stream of JSON records (e.g. notifications): it runs `fn` on
  every record, in order, and persists its offset.
* Persists the fingerprint (watch) or offset (stream) of the last input acted on, so a restart doesn't re-fire.
* **Crashes: at-most-once, with visible uncertainty.** Exactly-once is impossible for external effects. A run
  writes an intent record before acting and a completion after; on restart, an intent without a completion is **not
  re-run**: it is logged `uncertain` and the user is notified. An intent that can't be written means no run: the
  rule pauses, its input unmarked. (Never guess state, applied to rules.)
* Actions run as the principal `rule:<id>`, whose authority is its creator's **current** grants; the log records
  both.
* Loops bounded: a causation chain ("caused by rule R", carried through the invalidations a command triggers inside
  grovy; past N, e.g. 8, the chain stops, **the rule is paused** and the user told), a per-rule rate limit (interval
  and burst, adjustable), a **global budget** across all rules, and fuel. An effect that leaves grovy (a process
  changing a file) loses the chain: the rate limits are the backstop.
* One evaluation at a time per rule; actions in order, each checked against grants; an `ask` says which rule asks.
* Observable with our own primitives: `rule.get` → `Watch<RuleState>` (on/paused, last run/error, count, and
  `log`: a Stream of runs); ⚙ → Rules on the phone (pause, resume, remove, log).
* Creation needs no permission (permissive defaults), but a rule a **session** creates **notifies the user** (a
  notice they can pause it from, not a consent). A plugin can't make rules of its own (nothing ties a rule to the
  plugin's code once it is unloaded or replaced); a session only once it has a stable id.

| | twig (pure) | command (effectful) |
|---|---|---|
| written in | twig | Python (plugin), JS (page) |
| a value? | yes: sent, stored, inspected | no: referenced by name / Callable |
| runs | anywhere | where defined |
| who may supply it | anyone | the user (installing code) |

## 7. Surfaces

* **Agents use the CLI and the Python library**, not a pile of MCP tools (Freehand: 20 preset tools in context is the
  anti-pattern; Claude already has bash and composes `grovy … --json` with `jq`, loops and scripts). Optional
  `grovy mcp` export, off by default. The CLI must be fast (socket, no heavy imports): agents may call it in loops.
* **SessionStart context shrinks to a generated hint of a line or two** (≈40–80 tokens), replacing `WIDGET_GUIDE`
  (≈450) and the other prose:
  > Replies are read on a phone: Markdown, `$LaTeX$`, and ```widget blocks (chart, stats, progress, checklist,
  > choices, form, diagram, image, file); `grovy help widget TYPE` for each. The `grovy` command controls grovy
  > (sessions, pages, git, github, …): `grovy help`.

  The noun list is generated and capped; plugins cannot add their own lines. `grovy help NAME` (200–400 tokens, on
  demand) prints a command's doc and schema; `grovy help extensions` replaces an injected extension guide. A model
  can read its own meter: `grovy session get self --json`.
* **Widgets are a schema registry**: each type declared once as data (name, schema, one-line doc) in
  `extensions/widgets.json` and `~/.config/grovy/widgets/*.json` (a file, because the daemon can't see what the page
  registers). The daemon loads them, `load_index()` passes them to the page, renderers get validated specs (their
  hand-written checks go). `grovy image` → stream + `image` widget; `grovy x share` → stream + `file` widget;
  `grovy page publish` → `page.new`; `grovy x doc note` → `doc.note.new`. Invalid widgets in a reply are shown on the
  phone; handing the error back to Claude would be a preset decision, so not by default.
* **Page**: palette and menus generated from the registry; page commands via `grovy.define`; forms overridable.
* **TUI**: later; "render the current value of these watches".

## 8. Other machines

* The dispatcher routes by **domain-type arguments** (`pc:t1` → the PC); otherwise an optional `machine`. Arguments
  naming two machines → `invalid` (cross-machine logic belongs in the caller's script). The hub forwards to the peer's
  `/api/cmd/NAME` with `pc:` stripped, and re-prefixes the result.
* **Checked on both sides, never amplified**: the hub checks the caller's grants (never-grantable included) first,
  then forwards the caller's **full principal id, attested by the hub** (`hub/session:abc`), not its own power:
  `user` stays `user`; anything else gets the peer's grants for that id if its `grants.json` names it, else the
  peer's session defaults (a never-grantable command is refused again there). The hub's grants see the machine as
  `("grovy:machine", "pc")` when nothing else in the call names it (routed by a handle, or `--machine` with a stream
  handle), so `stream.get(pc)` binds those too; a call naming `pc:a` is matched by `pc:a` alone (an allow-list
  `session.get(pc:*)` allows it). Today the hub calls peers with their
  full token: without this a hub session would reach a peer as the user (confused deputy).
* **Handles from a peer are proxied by the hub** as hub handles whose origin includes the remote one; they are never
  forwarded raw.
* The link stays one-way (no PC → hub calls; later, with delegation).
* Registries are per machine, never merged: `grovy help --machine pc`; the palette asks the open session's machine.
  Watches forward one bit per change.

*Status (phase 7a, done; `DESIGN.md` → "Commands on other machines").* `machine` is beside the arguments, never in
them (`?machine=`, socket `"machine"`, `--machine`, `machine=`), so no schema can collide with it. The principal goes
in `X-Grovy-Principal` (`user` or `HUB/PRINCIPAL`, HUB the hub's short host name), and on the peer is
`peer:HUB/PRINCIPAL` with grants.json's `"peers"` section (`HUB`, then `HUB/PRINCIPAL`) over the session defaults,
never asking. Forwarded calls use new routes (`/api/peer/cmd/NAME`, `/api/peer/watch`) rather than `/api/cmd`, so an
older peer answers 404 (`not_found`, `data.older`) instead of running a session's call as the user; the page then
uses the older route. A watch forwards the peer's whole "changed" message (its value rewritten), not one bit, so the
reader needs no second round trip.

## 9. Worked examples

### File explorer (plugin `files` + extension `files.js`)

* Commands `files.list {path, where?, sort_by?}`, `files.get` (stat, small contents), `files.new`, `files.rename`,
  `files.move`, `files.remove` (destructive), `files.upload {to, file: Stream}`. Large reads return a Stream.
  *Done (shell phases 1 and 3):* list, get, `files.new {path, dir?, text?, from: Stream?, if_absent}` (which is the
  upload), `files.rename` (moves too, on one file system: `move` isn't a verb), `files.remove`; their paths are
  `grovy:entry` (a link itself), see `DESIGN.md` → "Files and the twig shell".
* Page: `files.open` (a `{pane: true}` sheet), right-click items as Callables, `interactive` inline rename.
* Live: `watch(files.list {path})`; the plugin calls `grovy.invalidate("files", path)` when it sees a change.
* Grants: `files.remove(~/dev/**)` for a contained session, matched after realpath.

### Task manager (plugin `taskmgr`)

* `watch(session.list)` (state, context, cost), `watch(task.list {session})` (core `tasks.py`),
  `taskmgr.process.list` from `/proc` per pane tree; `taskmgr.process.stop {process}` where the domain type
  `taskmgr:process` **resolves only PIDs inside a grovy session's tree** (so it can't kill arbitrary processes) and
  scopes grants (`taskmgr.process.stop(self)`). Process output is a Stream.
* "Only tell me when a task goes over 50% CPU": a derived watch with a twig filter.
* Honest limit: a subagent can't be stopped from outside (no Claude Code API; Esc emits no hook); `task.stop` can
  only interrupt the whole session or kill a background process, and says so.

## 10. Migration

Each phase on its own branch, reviewed (parallel adversarial review for the big ones), leaving grovy working:

1. **Core machinery**: registry, schema validator, dispatcher, errors, `/api/cmd`, socket `cmd`, `grovy help`,
   `grovy call`, `grovy.call` (Python, JS). First slice end to end: `session.list/get/stop/resume/rename`, `page.*`;
   old routes and CLI verbs become aliases. Nothing user-only exposed yet.
2. **Identity and grants**: per-session sockets (hooks too), principals, never-grantable, `grants.json`, `ask` on the
   phone (bound to the versions shown); every socket operation from a session goes through the dispatcher; tups
   launcher mounts only the session's socket.
3. **Objects**: Watch/Cell (with versions), Stream/Writer, Promise/Resolver, handle encoding, persistence rules;
   live cards and downloads moved onto them. *(Done, but for that move: live cards need the page's widget frame to
   follow a watch, and `grovy.download` is plugin API; both go with phases 4 and 5, on their old paths meanwhile.
   Watching is a transport (`/api/watch`, socket `watch`, `grovy watch`), not a command.)*
4. **Page**: palette and menus as bindings from the registry, `grovy.define`/`interactive`, pins to the daemon.
   *(Done: pins are `session.set {session, pinned}`; grovyd's commands show in the palette once searched for. Live
   cards stay on their old path: one watch stream per card is over the per-client cap, and a card is conversation
   history, which a watch isn't; see `DESIGN.md` → "The page layer".)*
5. **Plugins**: `define`/`type`/`cell`/`stream`/`invalidate` in `Api`; migrate git, github, worktrees, doc, overleaf;
   extensions switch to `grovy.call`. *(Done, with `grovy.call` from plugins, `plugin.list` and share; the extensions
   keep the routes for other machines' sessions until commands are forwarded, phase 7.)*
6. **twig and rules**: parser, core, both evaluators, conformance suite, derived watches, rules.
7. **The rest**: remaining core routes (incl. `permission.answer` behind phase 2), peer forwarding, the generated
   SessionStart hint, the widget registry, optional `grovy mcp`. *(7b done: the hint (~550 characters, ~135 tokens,
   from ~4000), `grovy help widget [TYPE]` and the topics `widget`, `live`, `page`, `doc` for what isn't a command;
   `extensions/widgets.json` + `~/.config/grovy/widgets/*.json` with `widget.list/get`, checked on the page before the
   renderer; a minimal `grovy mcp` (tools/list, tools/call). `grovy image` and `grovy x share` still print a block
   (no stream yet), and doc notes are `doc.comment.new`; see `DESIGN.md` → "Widgets", "Commands". Peer forwarding done: 7a, §8. 7c done: the routes' actions as commands, user-only where they are a consent of yours;
   `grovy new/kill/resume/rename/forget` through them, directly only with grovyd down; the plugins' `grovy.interactive`
   forms.)*

Later: delegation, the TUI, peer → hub calls, stream merge, twig in grants beyond simple conditions.

## Review (2026-12-08)

An outside architecture review found the design coherent and flagged interactions; all resolutions above were
adopted: shared watches keyed by principal, consent bound to versions, handle origins, legacy socket paths through
the dispatcher, fuel charging allocation, full remote principal ids and proxied handles, rule identity, syntactic
`_`, path-backed streams as original bytes or nothing, `(epoch, n)` versions, plugin results always validated,
fail-closed grant conditions, `rule(stream, fn)` and at-most-once rules, twig versioning, `stream.new` and
`rule.get().log` for the verb slips.

## Open

* Exact fuel costs, rate-limit defaults, causation depth (as built in 6b: where 200k, watch map 100k, rule 100k,
  condition 10k fuel; a rule's burst 5 then one per 12 s, 60 acting runs a minute for all, chain 8; tune with use). (Retention, phase 3: TTL 24 h after the last change, at
  most 30 days, 7 for a stream not made by you; open window 16 MB; 100 MB a stream, 1 GB in all, 500 streams and
  256 MB per caller other than you; recomputation at most every 0.1 s.)
* Live pages through a read-only watch: needs the user's agreement (page sandbox).
