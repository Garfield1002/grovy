"""Rules: effects as data (docs/commands.md §6; DESIGN.md → "Rules").

A rule is a source and a twig function. The function can't do anything: it returns **Callables as data**, a list of
{"cmd": NAME, "args": {...}}, which grovy runs as the principal `rule:ID` on its creator's **current** authority
(registry.Registry.decide), never more: never a user-only or NEVER command (even for a rule you made), never an ask
(rules never ask: a grant saying ask refuses the action).

    rule.new {watch: SPEC, fn}            on each "changed" of a watch (watches.py spec, map/filter included)
    rule.new {stream: "notification", fn} on every record of a stream, in order

* **Edges are free**: a mapped watch says "changed" only when its output changes; a rule also remembers the
  fingerprint of the last value it ran on (persisted), so a restart, a re-subscription or a resume doesn't run it
  again on the same value. A watch rule can miss transient states (A -> B -> A between two recomputations): it is
  not an event handler. A stream rule sees every record and keeps its offset (the next record's number).
* **At most once, visibly.** Before running the actions of a run, an intent (the actions, the input's mark) is
  written to rules.json and synced; after them, its completion. At start, an intent without a completion is **not
  re-run**: it is logged `uncertain` and you are notified.
* **Loops are bounded**: a causation chain (the rules whose actions caused this change, carried through the
  invalidations those actions make inside grovy: objects.caused_by) longer than CHAIN_MAX pauses the rule; so does
  going over its rate (a burst of `burst` runs, then one per `every` seconds) or the global budget of all rules
  (GLOBAL_MAX runs a minute). Each pause tells you. The function has FUEL_RULE fuel per run. An effect that leaves
  grovy (a file changing) loses the chain: the rates are the backstop.
* **One evaluation at a time per rule** (a thread each), actions in order, each checked against the grants as it
  runs.
* **Observability**: `rule.get` (watchable) gives its state, counts, last run and error, and its log (numbered
  records, from an offset, like notification.list); ⚙ → Rules on the phone (extensions/rules.js).
* A rule a session (or a program on this computer) makes **notifies you**: a notice you can pause it from, not a
  consent. Rules survive a restart, re-authorized as they run; a rule whose creating session is gone (forgotten) is
  disabled.
"""
import collections
import hashlib
import json
import os
import secrets
import threading
import time

from . import core, fns, objects, records, twig, watches
from .registry import Caller, CmdError

CHAIN_MAX = 8            # rules in one causation chain: past it, the rule that would extend it is paused
BURST, EVERY = 5, 12.0   # default rate: 5 runs at once, then one per 12 s (runs that act; evaluations are free)
GLOBAL_MAX = 60          # runs that act, all rules together, per minute
ACTIONS_MAX = 10         # actions one run may return
RULES_MAX, PER_CREATOR = 256, 32
RETRY = 30.0             # seconds before following a source that failed again
LOG_KEEP = 500
SAVE_EVERY = 30.0        # an input that gave no actions is persisted lazily (re-evaluated after a crash, at worst)
STREAMS = ("notification",)
ENV = {"type": "object", "additionalProperties": False,
       "properties": {"now": {"type": "number"}, "rule": {"type": "string"}}}
NOTIFICATION = {"type": "object", "additionalProperties": False, "properties": {
    "n": {"type": "integer"}, "ts": {"type": "number"}, "session": {"type": ["string", "null"]},
    "kind": {"enum": ["input", "done", "error"]}, "text": {"type": "string"}, "limited": {"type": "boolean"}}}
ID_LEN = 8
_SAVE_LOCK = threading.Lock()   # orders writes of rules.json (one tmp name per process: shared by every Rules)


def _fp(v):
    return hashlib.sha256(twig.dumps(v).encode()).hexdigest()


def _spec_text(spec):
    """A watch spec for people: its functions as text."""
    if not isinstance(spec, dict):
        return spec
    out = {}
    for k, v in spec.items():
        if k in ("map", "filter") and isinstance(v, list):
            out[k] = fns.text(v)
        elif k == "zip" and isinstance(v, list):
            out[k] = [_spec_text(x) for x in v]
        else:
            out[k] = v
    return out


def _callables(out):
    """A run's result as [(cmd, args)]; raises ValueError for anything else."""
    if fns.is_err(out) or fns.is_unknown(out):
        raise ValueError(fns.describe(out))
    if not isinstance(out, list):
        raise ValueError("the function must return a list of {cmd, args} (" + fns.describe(out) + ")")
    if len(out) > ACTIONS_MAX:
        raise ValueError(f"{len(out)} actions: at most {ACTIONS_MAX} a run")
    got = []
    for i, c in enumerate(out):
        if not (isinstance(c, dict) and isinstance(c.get("cmd"), str) and set(c) <= {"cmd", "args"}
                and isinstance(c.get("args", {}), dict)):
            raise ValueError(f'action {i}: a Callable is {{cmd: "noun.verb", args: {{...}}}} ({fns.describe(c)})')
        got.append((c["cmd"], c.get("args") or {}))
    return got


class Rule:
    FIELDS = ("id", "name", "watch", "stream", "fn", "fn_text", "creator", "created", "state", "why", "fp",
              "offset", "intent", "runs", "evals", "errors", "last_run", "last_error", "burst", "every")

    def __init__(self, d):
        for k in self.FIELDS:
            setattr(self, k, d.get(k))
        self.runs, self.evals, self.errors = self.runs or 0, self.evals or 0, self.errors or 0
        self.burst = self.burst or BURST
        self.every = self.every or EVERY
        self.tokens, self.refilled = float(self.burst), time.monotonic()
        self.wake = threading.Event()
        self.thread, self.removed = None, False
        self.log = None

    def to_json(self):
        return {k: getattr(self, k) for k in self.FIELDS}

    def creator_caller(self):
        c = self.creator or {}
        return Caller(str(c.get("principal") or "unknown"), c.get("session"), c.get("cwd"), c.get("claimed"))

    def caller(self, cause=None):
        return Caller.for_rule(self.id, self.creator_caller(), cause)


class Rules:
    def __init__(self, store, sdir=None):
        self.store = store
        self.dir = sdir or store.dir
        self.path = os.path.join(self.dir, "rules.json")
        self.logdir = os.path.join(self.dir, "rules")
        self.lock = threading.RLock()   # this module's state only; never held while calling a command or Store
        self.save_lock = _SAVE_LOCK
        self.rules = {}
        self.global_runs = collections.deque()
        self.stream_cond = threading.Condition()
        self.dirty, self.saved_at = False, 0.0
        self.running = False
        old = store.notifications.on_append

        def appended():
            if old:
                old()
            with self.stream_cond:
                self.stream_cond.notify_all()
        store.notifications.on_append = appended
        self._load()

    # ------------------------------------------------------------ persistence
    def _load(self):
        raw = core.read_json(self.path, [])
        uncertain = []
        for d in raw if isinstance(raw, list) else []:
            if not isinstance(d, dict) or not isinstance(d.get("id"), str):
                continue
            r = Rule(d)
            try:   # re-checked as any new rule is: a stored function or spec this grovy can't run is an error
                if r.watch is not None:
                    r.watch = watches.check(self.store, r.watch)
                r.fn = fns.compile_fn(r.fn, {}, ENV, "fn")
            except (CmdError, fns.FnError, ValueError) as e:
                r.state, r.why = "paused", f"can't be loaded: {getattr(e, 'message', e)}"
            r.log = records.RecordLog(os.path.join(self.logdir, r.id + ".jsonl"), LOG_KEEP)
            self.rules[r.id] = r
            if r.intent:
                uncertain.append(r)
        self._uncertain = uncertain

    def _save(self, now=True):
        """rules.json, atomically and synced (now=False: at most every SAVE_EVERY, for what can safely be redone)."""
        with self.lock:
            if not now and time.monotonic() - self.saved_at < SAVE_EVERY:
                self.dirty = True
                return
            self.dirty, self.saved_at = False, time.monotonic()
            data = [r.to_json() for r in self.rules.values() if not r.removed]
        with self.save_lock:
            try:
                core.atomic_write_json(self.path, data)
            except OSError as e:
                print(f"grovyd: can't save rules: {e}", flush=True)

    def flush(self):
        if self.dirty:
            self._save(now=False)

    def _changed(self, r):
        self.store.objects.invalidate("rule:" + r.id, "rule")

    def _log(self, r, kind, **data):
        r.log.append(dict(data, kind=kind), objects.current_cause())
        self._changed(r)

    def _tell(self, r, text, kind="error"):
        c = r.creator or {}
        self.store._notify(c.get("session") if c.get("principal") == "session" else "", kind,
                           f"rule {r.name or r.id}: {text}")

    # ------------------------------------------------------------ running
    def start(self):
        """Start every rule that is on (grovyd's start-up): runs interrupted by the last stop are logged uncertain
        and you are told, never re-run."""
        os.makedirs(self.logdir, mode=0o700, exist_ok=True)
        for r in self._uncertain:
            self._mark(r, r.intent.get("fp"), r.intent.get("offset"))   # its input was acted on, as far as we know
            acts = ", ".join(a.get("cmd", "?") for a in (r.intent or {}).get("actions") or [])
            self._log(r, "uncertain", actions=(r.intent or {}).get("actions"),
                      message="grovyd stopped during this run: its actions may or may not have happened")
            r.intent = None
            self._tell(r, f"grovyd stopped during a run ({acts}): it may or may not have happened, and it is "
                          "not run again")
        self._uncertain = []
        self._save()
        self.running = True
        with self.lock:
            todo = list(self.rules.values())
        for r in todo:
            self._spawn(r)

    def stop(self):
        self.running = False
        with self.lock:
            todo = list(self.rules.values())
        for r in todo:
            r.wake.set()
        with self.stream_cond:
            self.stream_cond.notify_all()
        if self.dirty:
            self._save()

    def _spawn(self, r):
        if not self.running or r.removed or (r.thread is not None and r.thread.is_alive()):
            return
        r.thread = threading.Thread(target=self._loop, args=(r,), daemon=True, name="grovy-rule-" + r.id)
        r.thread.start()

    def _owner_gone(self, r):
        c = r.creator or {}
        if c.get("principal") != "session":
            return False
        st = self.store
        with st.lock:
            return st._canon(c.get("session")) not in st.sessions

    def _alive(self, r):
        return self.running and not r.removed and r.state == "on"

    def _loop(self, r):
        while self.running and not r.removed:
            if r.state != "on":
                r.wake.wait(5)
                r.wake.clear()
                continue
            if self._owner_gone(r):
                self._set_state(r, "disabled", f"{(r.creator or {}).get('session')}, the session that made it, "
                                               "is gone", tell=True)
                continue
            try:
                if r.watch is not None:
                    self._follow_watch(r)
                else:
                    self._follow_stream(r)
            except CmdError as e:
                self._error(r, f"can't follow its source: {e.message}")
                r.wake.wait(RETRY)
                r.wake.clear()
            except Exception as e:   # never the end of the rule's thread
                self._error(r, f"internal error: {type(e).__name__}: {e}")
                r.wake.wait(RETRY)
                r.wake.clear()

    def _follow_watch(self, r):
        sub = watches.open_spec(self.store, r.caller(), r.watch, checked=True)
        try:
            while self._alive(r):
                m = sub.next(timeout=1.0)
                if m is None:
                    self.flush()
                    continue
                if m.get("end"):
                    raise CmdError("unavailable", "its watch ended")
                if "error" in m and getattr(sub, "final", False):
                    raise CmdError(m["error"].get("code") or "failed", m["error"].get("message") or "")
                v = watches.value_of(m)
                fp = _fp(v)
                if fp == r.fp:   # acted on this very value already (before a restart, a resume, a re-subscription)
                    continue
                self._run(r, v, getattr(sub, "cause", None), fp=fp)
        finally:
            sub.close()

    def _follow_stream(self, r):
        st = self.store
        log = st.notifications
        reg = st.registry
        while self._alive(r):
            d = reg.authorize(st, r.caller(), "notification.list", [])
            if d != "allow":
                raise CmdError("denied", "reading notifications isn't allowed for its creator")
            if r.offset is None:
                r.offset = log.read(None, 1)["next"]
            try:
                got = log.read(r.offset, 50, with_cause=True)
            except LookupError as e:
                self._log(r, "missed", message=f"records {r.offset} to {e.args[0] - 1} were dropped before it "
                                               "read them")
                self._tell(r, "it missed notifications (dropped before it could read them)")
                r.offset = e.args[0]
                continue
            if not got["records"]:
                with self.stream_cond:
                    if log.read(r.offset, 1)["records"] or not self._alive(r):
                        continue
                    self.stream_cond.wait(1.0)
                self.flush()
                continue
            sees = self._sees(r)
            for rec, cause in got["records"]:
                if not self._alive(r):
                    return
                if sees is not True and rec.get("session") != sees:
                    rec = dict({k: v for k, v in rec.items() if k != "text"}, limited=True)
                self._run(r, rec, cause, offset=rec["n"] + 1)

    def _sees(self, r):
        c = r.creator or {}
        if c.get("principal") == "user":
            return True
        return c.get("session") if c.get("principal") == "session" else None

    def _take(self, r):
        """A rate token for a run that acts: None, or why not (the rule is then paused)."""
        now = time.monotonic()
        r.tokens = min(float(r.burst), r.tokens + (now - r.refilled) / r.every)
        r.refilled = now
        if r.tokens < 1:
            return f"too many runs: more than {r.burst} at once, then one per {r.every:g} s (rule.set rate)"
        with self.lock:
            while self.global_runs and now - self.global_runs[0] > 60:
                self.global_runs.popleft()
            if len(self.global_runs) >= GLOBAL_MAX:
                return f"all rules together ran more than {GLOBAL_MAX} times in a minute"
            self.global_runs.append(now)
        r.tokens -= 1
        return None

    def _run(self, r, value, cause, fp=None, offset=None):
        """One evaluation, and its actions if it returns any. Marks the input acted on before acting."""
        chain = tuple(cause or ()) + (r.id,)
        r.evals += 1
        out = fns.run(r.fn, value, {"now": time.time(), "rule": r.id}, fns.FUEL_RULE)
        try:
            actions = _callables(out)
        except ValueError as e:
            self._mark(r, fp, offset)
            self._error(r, f"its function: {e}", input=core.clip(value, 500))
            return
        if not actions:
            self._mark(r, fp, offset)
            self._save(now=False)
            self._changed(r)
            return
        if len(chain) > CHAIN_MAX:
            self._mark(r, fp, offset)
            self._set_state(r, "paused", f"a loop: it would be the {len(chain)}th rule in one chain of causes "
                                         f"({' -> '.join(chain[-CHAIN_MAX - 1:])}), past {CHAIN_MAX}", tell=True)
            return
        why = self._take(r)
        if why:
            self._mark(r, fp, offset)
            self._set_state(r, "paused", why, tell=True)
            return
        acts = [{"cmd": c, "args": a} for c, a in actions]
        with self.lock:
            self._mark(r, fp, offset)
            r.intent = {"at": core.now(), "actions": core.clip(acts, 2000), "cause": list(chain), "fp": fp,
                        "offset": offset}
        self._save()   # the intent, synced, before anything happens
        done = []
        caller = r.caller(chain)
        for c, a in actions:
            if not self._alive(r):
                done.append({"cmd": c, "skipped": "the rule was paused or removed"})
                continue
            try:
                with objects.caused_by(chain):
                    res = self.store.registry.call(self.store, c, a, caller, ask=False,
                                                   no_ask="and rules never ask: it needs a grant that allows it")
                done.append({"cmd": c, "ok": True, "result": core.clip(res, 500)})
            except CmdError as e:
                done.append({"cmd": c, "error": {"code": e.code, "message": e.message[:500]}})
        errs = [d for d in done if "error" in d]
        with self.lock:
            r.intent = None
            r.runs += 1
            r.last_run = core.now()
            if errs:
                r.errors += 1
                r.last_error = f"{errs[0]['cmd']}: {errs[0]['error']['message']}"
        self._save()
        self._log(r, "run", input=core.clip(value, 500), actions=done, cause=list(chain))

    def _mark(self, r, fp, offset):
        if fp is not None:
            r.fp = fp
        if offset is not None:
            r.offset = offset

    def _error(self, r, msg, **data):
        with self.lock:
            r.errors += 1
            r.last_error = msg[:500]
        self._save(now=False)
        self._log(r, "error", message=msg[:2000], **data)

    def _set_state(self, r, state, why=None, tell=False):
        with self.lock:
            if r.state == state and r.why == why:
                return
            r.state, r.why = state, why
        self._save()
        self._log(r, state, message=why)
        if tell:
            self._tell(r, f"{state}: {why}")
        r.wake.set()

    # ------------------------------------------------------------ commands
    def view(self, r, log_from=None, log_max=50):
        d = {"id": r.id, "name": r.name, "state": r.state, "why": r.why,
             "source": {"watch": _spec_text(r.watch)} if r.watch is not None else {"stream": r.stream},
             "fn": r.fn_text or fns.text(r.fn), "creator": {k: (r.creator or {}).get(k) for k in ("principal", "session")},
             "created": r.created, "runs": r.runs, "evaluations": r.evals, "errors": r.errors,
             "last_run": r.last_run, "last_error": r.last_error, "rate": {"burst": r.burst, "every": r.every}}
        if r.stream is not None:
            d["offset"] = r.offset
        if log_from is not False:
            try:
                d["log"] = r.log.read(log_from, log_max)
            except LookupError as e:
                d["log"] = {"records": [], "next": e.args[0], "earliest": e.args[0], "gone": True}
        return d

    def visible(self, caller, r):
        """You see every rule; anyone else the rules they made (a rule sees none)."""
        if caller.is_user:
            return True
        c = r.creator or {}
        return caller.rule is None and c.get("principal") == caller.principal and c.get("session") == caller.session

    def get(self, rid, caller):
        with self.lock:
            r = self.rules.get(rid)
        if r is None or r.removed or not self.visible(caller, r):
            raise CmdError("not_found", f"no rule {rid!r} (rule.list lists yours)")
        return r

    def new(self, caller, watch=None, stream=None, fn=None, name=None, rate=None, from_start=False):
        if caller.rule is not None:
            raise CmdError("denied", "a rule can't make rules")
        if (watch is None) == (stream is None):
            raise CmdError("invalid", "a rule follows one source: watch (a watch spec) or stream (notification)")
        if stream is not None and stream not in STREAMS:
            raise CmdError("invalid", f"stream: one of {', '.join(STREAMS)}")
        spec = watches.check(self.store, watch) if watch is not None else None
        if spec is not None:   # its creator may follow it now (it is followed as the rule, on that authority)
            watches.open_spec(self.store, Caller.for_rule("new", caller), spec, checked=True).close()
        try:
            core_ = fns.compile_fn(fn, NOTIFICATION if stream == "notification" else {}, ENV, "fn")
        except fns.FnError as e:
            raise CmdError("invalid", f"rule.new: {e}", {"errors": e.errors} if e.errors else None)
        creator = {"principal": caller.principal, "session": caller.session, "cwd": caller.cwd,
                   "claimed": caller.claimed}
        with self.lock:
            live = [r for r in self.rules.values() if not r.removed]
            if len(live) >= RULES_MAX:
                raise CmdError("unavailable", f"too many rules ({RULES_MAX})")
            mine = [r for r in live if (r.creator or {}).get("principal") == caller.principal
                    and (r.creator or {}).get("session") == caller.session]
            if not caller.is_user and len(mine) >= PER_CREATOR:
                raise CmdError("unavailable", f"too many rules made by {caller.describe()} ({PER_CREATOR})")
            rid = secrets.token_hex(ID_LEN // 2)
            while rid in self.rules:
                rid = secrets.token_hex(ID_LEN // 2)
            r = Rule({"id": rid, "name": name, "watch": spec, "stream": stream, "fn": core_,
                      "fn_text": fn if isinstance(fn, str) else fns.text(core_), "creator": creator,
                      "created": core.now(), "state": "on",
                      "offset": (1 if from_start else self.store.notifications.read(None, 1)["next"]) if stream else None,
                      "burst": (rate or {}).get("burst"), "every": (rate or {}).get("every")})
            r.log = records.RecordLog(os.path.join(self.logdir, rid + ".jsonl"), LOG_KEEP)
            self.rules[rid] = r
        os.makedirs(self.logdir, mode=0o700, exist_ok=True)
        self._save()
        self._log(r, "created", by=caller.describe())
        if not caller.is_user:   # a notice you can pause it from, not a consent
            self.store._notify(caller.session or "", "input",
                               f"{caller.describe()} made a rule ({r.name or rid}): ⚙ → Rules to see, pause or remove it")
        self._spawn(r)
        return self.view(r, log_from=False)

    def _may_change(self, caller, r):
        if caller.is_user:
            return
        if caller.rule is not None or not self.visible(caller, r):
            raise CmdError("denied", "only you and whoever made a rule may change it")

    def set(self, caller, rid, on=None, rate=None, name=None):
        r = self.get(rid, caller)
        self._may_change(caller, r)
        if rate is not None:
            with self.lock:
                r.burst, r.every = rate.get("burst", r.burst), rate.get("every", r.every)
                r.tokens = min(r.tokens, float(r.burst))
        if name is not None:
            r.name = name
        if on is not None:
            if on and r.state == "disabled" and self._owner_gone(r):
                raise CmdError("conflict", f"disabled: {r.why}")
            self._set_state(r, "on" if on else "paused", None if on else f"paused by {caller.describe()}")
            if on:
                with self.lock:
                    r.tokens = float(r.burst)
                self._spawn(r)
        self._save()
        self._changed(r)
        return self.view(r, log_from=False)

    def remove(self, caller, rid):
        r = self.get(rid, caller)
        self._may_change(caller, r)
        with self.lock:
            r.removed = True
            self.rules.pop(rid, None)
        r.wake.set()
        self._save()
        self._changed(r)
        try:
            os.unlink(os.path.join(self.logdir, rid + ".jsonl"))
        except OSError:
            pass
        return {"rule": rid, "status": "removed"}

    def list(self, caller):
        with self.lock:
            todo = [r for r in self.rules.values() if not r.removed]
        return [self.view(r, log_from=False) for r in sorted(todo, key=lambda r: r.created or 0)
                if self.visible(caller, r)]


# ------------------------------------------------------------------ commands (defined by corecmds.build)
def _rules(call):
    if call.store.rules is None:
        raise CmdError("unavailable", "rules aren't running here (grovyd starts them)")
    return call.store.rules


def _resolve_rule(value, call, path):
    rs = _rules(call)
    rs.get(value, call.caller)   # not_found unless it exists and the caller may see it
    return value


def _complete_rule(prefix, call):
    rs = call.store.rules
    if rs is None:
        return []
    return [r["id"] for r in rs.list(call.caller) if r["id"].startswith(prefix)]


RATE = {"type": "object", "additionalProperties": False, "properties": {
    "burst": {"type": "integer", "minimum": 1, "maximum": 100, "description": "runs at once"},
    "every": {"type": "number", "minimum": 0.1, "maximum": 86400, "description": "then one per this many seconds"}}}


def define(reg):
    RULE = {"$ref": "grovy:rule"}
    reg.type("grovy:rule", {"type": "string", "maxLength": 32}, _resolve_rule, _complete_rule,
             doc="a rule's id (rule.list)")
    reg.define("rule.new", lambda c: _rules(c).new(
                   c.caller, c.args.get("watch"), c.args.get("stream"), c.args["fn"], c.args.get("name"),
                   c.args.get("rate"), c.args.get("from_start", False)),
               {"type": "object", "required": ["fn"], "properties": {
                   "watch": {"type": "object", "description": 'a watch spec to follow: {"cmd": "session.get", '
                             '"args": {"session": "t1"}, "map": "_.session.state"}, {"every": "1h"}, {"zip": [...]}'},
                   "stream": {"enum": list(STREAMS), "description": "a stream of records to follow, every one"},
                   "fn": fns.fn_schema(None, ENV, "twig: the watch's value (or one record) -> a list of "
                                                  '{cmd, args} to run, e.g. \'s => s == "idle" ? [{cmd: '
                                                  '"page.remove", args: {page: "t1/draft"}}] : []\''),
                   "name": {"type": "string", "maxLength": 64},
                   "rate": RATE,
                   "from_start": {"type": "boolean", "default": False,
                                  "description": "a stream rule: from the oldest record kept, not from now"}}},
               columns=["id", "name", "state"],
               doc="A rule: when a watch changes (or a record arrives), run a twig that returns commands to run, "
                   "on your authority as it is then. A session's rule is shown to the user.")
    reg.define("rule.list", lambda c: _rules(c).list(c.caller), read=True, depends=["rule"],
               columns=["id", "name", "state", "runs", "last_error"],
               doc="Rules (yours; the user sees all): state, counts, last error.")
    reg.define("rule.get", lambda c: _rules(c).view(_rules(c).get(c.args["rule"], c.caller), c.args.get("from"),
                                                    c.args.get("max", 50)),
               {"type": "object", "required": ["rule"], "properties": {
                   "rule": RULE,
                   "from": {"type": "integer", "minimum": 1, "description": "its log from this record (log.next)"},
                   "max": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50}}},
               read=True, depends=["rule:{rule}"],
               doc="One rule: on/paused/disabled and why, its counts, last run and error, and its log (numbered "
                   "records: read on from log.next; watch it to follow).")
    reg.define("rule.set", lambda c: _rules(c).set(c.caller, c.args["rule"], c.args.get("on"), c.args.get("rate"),
                                                   c.args.get("name")),
               {"type": "object", "required": ["rule"], "properties": {
                   "rule": RULE, "on": {"type": "boolean", "description": "resume (true) or pause (false)"},
                   "rate": RATE, "name": {"type": "string", "maxLength": 64}}},
               doc="Pause or resume a rule, or change its rate or name.")
    reg.define("rule.remove", lambda c: _rules(c).remove(c.caller, c.args["rule"]),
               {"type": "object", "required": ["rule"], "properties": {"rule": RULE}},
               destructive=True, doc="Remove a rule (and its log).")
