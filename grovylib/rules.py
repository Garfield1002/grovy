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
  re-run**: it is logged `uncertain` and you are notified. An intent that can't be written: nothing runs, the rule
  is paused, its input not marked.
* **Loops are bounded**: a causation chain (the rules whose actions caused this change, carried through the
  invalidations those actions make inside grovy: objects.caused_by, handed on to plugins' threads) longer than
  CHAIN_MAX pauses the rule; so does
  going over its rate (a burst of `burst` runs, then one per `every` seconds) or its creator's budget
  (CREATOR_MAX runs a minute; yours apart). All non-user creators together have NONUSER_MAX: past it the busiest
  creator's rule is paused and the others' runs deferred. A rate or budget pause leaves the input unmarked (it runs
  on resume); a loop pause marks it. Each pause tells its creator (rate-limited notices). The function has FUEL_RULE fuel per run. An effect that leaves
  grovy (a file changing) loses the chain: the rates are the backstop.
* **One evaluation at a time per rule** (a thread each), actions in order, each checked against the grants as it
  runs.
* **Observability**: `rule.get` (watchable) gives its state, counts, last run and error, and its log (numbered
  records, from an offset, like notification.list); ⚙ → Rules on the phone (extensions/rules.js).
* A rule a session (or a program on this computer) makes **notifies you**: a notice you can pause it from, not a
  consent. Rules survive a restart, re-authorized as they run; a rule whose creating session is gone (forgotten) is
  disabled. A plugin can't make rules (it has no identity a rule could outlive), nor a session without a stable id.
"""
import collections
import hashlib
import json
import os
import re
import secrets
import threading
import time

from . import core, fns, objects, records, twig, watches
from .registry import Caller, CmdError

CHAIN_MAX = 8            # rules in one causation chain: past it, the rule that would extend it is paused
BURST, EVERY = 5, 12.0   # default rate: 5 runs at once, then one per 12 s (runs that act; evaluations are free)
CREATOR_MAX = 60         # runs that act, all the rules of one creator together, per minute (yours apart)
NONUSER_MAX = 120        # ... and all rules but yours together: over it, the busiest creator's are paused
MADE_PER_HOUR = 20       # rules one creator other than you may make in an hour
NOTICE_GAP = 60.0        # seconds between notices about one creator's rules (the ones between are counted)
ACTIONS_MAX = 10         # actions one run may return
RULES_MAX, PER_CREATOR = 256, 32
DEFER_RETRY = 5.0        # seconds before a deferred run is tried again (same value / same record)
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


_VERSION_RE = re.compile(r"[0-9a-f]{8}:\d+\Z")


def _stable(v, volatile=()):
    """A value without what changes on its own: versions (`at`: their epoch is new at every start) and a command's
    volatile top-level fields (session.get's `now`). What a watch rule's fingerprint is taken of."""
    def strip(x):
        if isinstance(x, dict):
            return {k: strip(y) for k, y in x.items()
                    if not (k == "at" and isinstance(y, str) and _VERSION_RE.match(y))}
        if isinstance(x, list):
            return [strip(y) for y in x]
        return x
    if volatile and isinstance(v, dict):
        v = {k: y for k, y in v.items() if k not in volatile}
    return strip(v)


def read_offsets(sdir):
    """The highest notification number any stream rule has read past (its offset, synced with its intent): the
    records it read may not have reached the file before a crash, so new ones are never numbered below it
    (Store.__init__ reserves it before the first notification; a rule would skip a reused number)."""
    raw = core.read_json(os.path.join(sdir, "rules.json"), [])
    top = 0
    for d in raw if isinstance(raw, list) else []:
        if isinstance(d, dict):
            for v in (d.get("offset"), (d.get("intent") or {}).get("offset") if isinstance(d.get("intent"), dict)
                      else None):
                if isinstance(v, int) and not isinstance(v, bool) and v > top:
                    top = v
    return top


def _session_ident(name):
    """(canonical name, its stable id) of a session in sessions.json, None if it has none, or raise OSError/ValueError
    when that can't be told. The id is its entry's `created` (kept across restarts and renames; a new session of the
    same name gets a new one)."""
    from . import sessions
    reg = sessions.registry()
    canon = sessions.canonical_name(reg, name)
    e = reg.get(canon)
    if not isinstance(e, dict):
        return None
    return canon, e.get("created")


class Rule:
    FIELDS = ("id", "name", "stream", "creator", "created", "state", "why", "fp", "offset", "intent", "runs",
              "evals", "errors", "last_run", "last_error", "burst", "every")
    CODE = ("watch", "fn", "fn_text")   # beside rules.json, in rules/ID.json: written once, at creation

    def __init__(self, d):
        for k in self.FIELDS + self.CODE:
            setattr(self, k, d.get(k))
        self.runs, self.evals, self.errors = self.runs or 0, self.evals or 0, self.errors or 0
        self.burst = self.burst or BURST
        self.every = self.every or EVERY
        self.tokens, self.refilled = float(self.burst), time.monotonic()
        self.wake = threading.Event()
        self.thread, self.removed, self.broken = None, False, None
        self.raw = {k: d.get(k) for k in self.CODE}   # as stored: checked again on resume after a failed load
        self.volatile = ()
        self.log = None

    def to_json(self):
        return {k: getattr(self, k) for k in self.FIELDS}

    def creator_caller(self):
        c = self.creator or {}
        return Caller(str(c.get("principal") or "unknown"), c.get("session"), c.get("cwd"), c.get("claimed"))

    def caller(self, cause=None):
        return Caller.for_rule(self.id, self.creator_caller(), cause)

    def creator_key(self):
        """Whose budgets its runs count against: you, or one session (by its stable id), or local programs."""
        c = self.creator or {}
        if c.get("principal") == "user":
            return "user"
        return json.dumps([c.get("principal"), c.get("sid") if c.get("sid") is not None else c.get("session")])


class Rules:
    def __init__(self, store, sdir=None):
        self.store = store
        self.dir = sdir or store.dir
        self.path = os.path.join(self.dir, "rules.json")
        self.logdir = os.path.join(self.dir, "rules")
        self.lock = threading.RLock()   # this module's state only; never held while calling a command or Store
        self.save_lock = _SAVE_LOCK
        self.rules = {}
        self.runs_by = {}       # creator key -> deque of times of runs that acted (CREATOR_MAX, NONUSER_MAX)
        self.made_by = {}       # creator key -> deque of times it made a rule (MADE_PER_HOUR)
        self.told = {}          # creator key -> (time of the last notice, notices held back since)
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
    def _code_path(self, rid):
        return os.path.join(self.logdir, rid + ".json")

    def _check_code(self, r):
        """Compile a rule's stored spec and function again (as rule.new does); raises CmdError."""
        spec = watches.check(self.store, r.raw["watch"]) if r.raw.get("watch") is not None else None
        try:
            fn = fns.compile_fn(r.raw.get("fn"), NOTIFICATION if r.stream == "notification" else {}, ENV, "fn")
        except fns.FnError as e:
            raise CmdError("invalid", str(e))
        return spec, fn

    def _volatile(self, spec):
        if spec is None or spec.get("map") is not None or "cmd" not in spec:
            return ()
        c = self.store.registry.get(spec["cmd"])
        return tuple(getattr(c, "volatile", None) or ())

    def _load(self):
        raw = core.read_json(self.path, [])
        uncertain = []
        for d in raw if isinstance(raw, list) else []:
            if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not re.fullmatch(r"[0-9a-f]{8}", d["id"]):
                continue
            code = core.read_json(self._code_path(d["id"]), None)
            r = Rule(dict(d, **code) if isinstance(code, dict) else d)
            try:   # re-checked as any new rule is: a stored function or spec this grovy can't run is an error
                r.watch, r.fn = self._check_code(r)
                r.volatile = self._volatile(r.watch)
            except (CmdError, ValueError) as e:
                r.broken = f"can't be loaded: {getattr(e, 'message', e)}"
                r.state, r.why = "paused", r.broken
            r.log = records.RecordLog(os.path.join(self.logdir, r.id + ".jsonl"), LOG_KEEP)
            self.rules[r.id] = r
            if r.intent:
                uncertain.append(r)
        self._uncertain = uncertain
        self.store.notifications.reserve(read_offsets(self.dir))   # (Store did at start; again for a new file)

    def _save(self, now=True):
        """rules.json, atomically and synced (now=False: at most every SAVE_EVERY, for what can safely be redone).
        The snapshot is taken inside save_lock, so an older one can never be written over a newer one. Returns None
        once written (or put off, now=False), else why it couldn't be (left dirty: tried again later)."""
        with self.save_lock:
            with self.lock:
                if not now and time.monotonic() - self.saved_at < SAVE_EVERY:
                    self.dirty = True
                    return None
                self.dirty, self.saved_at = False, time.monotonic()
                data = [r.to_json() for r in self.rules.values() if not r.removed]
            try:
                core.atomic_write_json(self.path, data)
            except OSError as e:
                with self.lock:
                    self.dirty = True
                print(f"grovyd: can't save rules: {e}", flush=True)
                return f"can't write rules.json: {e.strerror or e}"
        return None

    def flush(self):
        if self.dirty:
            self._save(now=False)

    def _changed(self, r):
        self.store.objects.invalidate("rule:" + r.id, "rule")

    def _log(self, r, kind, **data):
        if r.removed:   # (its log file is gone: never written again)
            return
        r.log.append(dict(data, kind=kind), objects.current_cause())
        self._changed(r)

    def _tell(self, r, text, kind="error"):
        """A notice about a rule: non-urgent, at most one per creator every NOTICE_GAP. The ones in between are
        held and sent together when the gap ends (a timer): you always hear of every one, a few at a time. Also
        in the rule's log, always. kind: error for something wrong (it paused, a run may or may not have happened),
        done for news (a rule was made)."""
        c = r.creator or {}
        label = r.name if c.get("principal") == "user" and r.name else r.id   # (a session's name for it: not in a push)
        self._notice(r.creator_key(), c.get("session") if c.get("principal") == "session" else "", kind,
                     f"rule {label}: {text}")

    def _notice(self, key, target, kind, text):
        now = time.monotonic()
        with self.lock:
            last, held, timer = self.told.get(key, (None, [], None))
            if last is not None and now - last < NOTICE_GAP:
                held.append((kind, text))
                if timer is None:
                    timer = threading.Timer(NOTICE_GAP - (now - last), self._release, (key, target))
                    timer.daemon = True
                    timer.start()
                self.told[key] = (last, held, timer)
                return
            self.told[key] = (now, [], None)
        self.store._notify(target, kind, text)

    def _release(self, key, target):
        """The gap is over: what was held back, in one notice (an error if any of them is one)."""
        with self.lock:
            last, held, _ = self.told.get(key, (None, [], None))
            self.told[key] = (time.monotonic(), [], None)
        if held:
            kind = "error" if any(k == "error" for k, _ in held) else held[0][0]
            texts = [t for _, t in held]
            self.store._notify(target, kind, (f"{len(texts)} more notices about rules: " if len(texts) > 1 else "")
                               + "; ".join(texts[:5]) + (f"; and {len(texts) - 5} more (⚙ → Rules)" if len(texts) > 5 else ""))

    # ------------------------------------------------------------ owners
    def _owner_ok(self, r):
        """Whether its creator is still there: for a session, the same session (sessions.json's stable id, and in
        the daemon's list), followed through renames (creator.session is updated). Can't tell (sessions.json
        unreadable): None, and the caller acts on nothing (never a guess)."""
        c = r.creator or {}
        if str(c.get("principal")).startswith("plugin:"):   # (made before plugins were refused: never acts)
            return False
        if c.get("principal") != "session":
            return True
        if c.get("gone") or c.get("sid") is None:
            return False
        try:
            got = _session_ident(c.get("session"))
        except (OSError, ValueError):
            return None
        if got is None or (c.get("sid") is not None and got[1] != c.get("sid")):
            return False
        with self.store.lock:
            if got[0] not in self.store.sessions:
                return False
        if got[0] != c.get("session"):
            with self.lock:
                c["session"] = got[0]
            self._save()
        return True

    def _disable_gone(self, r):
        c = r.creator or {}
        if str(c.get("principal")).startswith("plugin:"):
            why = f"made by {c['principal']}: a plugin's rules can't act (it has no identity a rule could outlive)"
        elif c.get("principal") == "session" and c.get("sid") is None and not c.get("gone"):
            why = f"made by session {c.get('session')} with no stable id: it can't be told from a later one"
        else:
            why = f"{c.get('session')}, the session that made it, is gone"
        self._set_state(r, "disabled", why, tell=True)

    def forgotten(self, name, keep=None):
        """A session was forgotten (Store.forget, or grovy forget seen by reconcile): its rules are disabled now,
        before a new one can take its name. `keep`: the stable id of a new session that already has the name (its
        own rules stay)."""
        with self.lock:
            todo = [r for r in self.rules.values() if not r.removed and (r.creator or {}).get("principal") == "session"
                    and (r.creator or {}).get("session") == name
                    and (keep is None or (r.creator or {}).get("sid") != keep)]
        for r in todo:
            with self.lock:
                r.creator = dict(r.creator, gone=True)
            self._disable_gone(r)

    def renamed(self, old, new):
        """A session was renamed: its rules follow it (what they see, who may see them, `self`)."""
        with self.lock:
            todo = [r for r in self.rules.values() if (r.creator or {}).get("principal") == "session"
                    and (r.creator or {}).get("session") == old]
            for r in todo:
                r.creator = dict(r.creator, session=new)
        if todo:
            self._save()
            for r in todo:
                self._changed(r)

    def authority_ok(self, rid):
        """Whether rule `rid` may still act (its handles included): it exists, isn't disabled, and its creating
        session is the same one (stable id; sessions.json unreadable: no)."""
        with self.lock:
            r = self.rules.get(rid)
            if r is None or r.removed or r.state == "disabled":
                return False
            c = dict(r.creator or {})
        if c.get("gone") or str(c.get("principal")).startswith("plugin:"):
            return False
        if c.get("principal") != "session":
            return True
        if c.get("sid") is None:   # a session with no stable id: it can't be told from a later one of that name
            return False
        try:
            got = _session_ident(c.get("session"))
        except (OSError, ValueError):
            return False
        return got is not None and got[1] == c.get("sid")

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

    def _alive(self, r):
        return self.running and not r.removed and r.state == "on"

    def _loop(self, r):
        while self.running and not r.removed:
            if r.state != "on":
                r.wake.wait(5)
                r.wake.clear()
                continue
            ok = self._owner_ok(r)
            if ok is None:   # can't tell now: wait, act on nothing
                r.wake.wait(RETRY)
                r.wake.clear()
                continue
            if not ok:
                self._disable_gone(r)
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
        held = None   # a deferred run: (value, cause, fp, when to try again)
        try:
            while self._alive(r):
                m = sub.next(timeout=1.0)
                if m is None:
                    self.flush()
                    if held is not None and time.monotonic() >= held[3]:
                        v, cause, fp, _ = held
                        held = None
                        if fp != r.fp and self._run(r, v, cause, fp=fp) == "deferred":
                            held = (v, cause, fp, time.monotonic() + DEFER_RETRY)
                    continue
                if m.get("end"):
                    raise CmdError("unavailable", "its watch ended")
                if "error" in m and getattr(sub, "final", False):
                    raise CmdError(m["error"].get("code") or "failed", m["error"].get("message") or "")
                v = watches.value_of(m)
                fp = _fp(_stable(v, r.volatile))
                if fp == r.fp:   # acted on this very value already (before a restart, a resume, a re-subscription)
                    held = None
                    continue
                held = None   # (a newer value replaces a deferred one: a watch is about the current value)
                if self._run(r, v, getattr(sub, "cause", None), fp=fp) == "deferred":
                    held = (v, getattr(sub, "cause", None), fp, time.monotonic() + DEFER_RETRY)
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
                if self._run(r, rec, cause, offset=rec["n"] + 1) == "deferred":   # from this record again, later
                    r.wake.wait(DEFER_RETRY)
                    r.wake.clear()
                    break

    def _sees(self, r):
        c = r.creator or {}
        if c.get("principal") == "user":
            return True
        return c.get("session") if c.get("principal") == "session" else None

    def _take(self, r):
        """Room for a run that acts: None (go), ("pause", why) or ("defer", why). Its own rate first, then its
        creator's budget (yours apart from everyone else's), then all the others' together: over that, only the
        creator with the most runs in the last minute is paused; anyone else's run is deferred."""
        now = time.monotonic()
        r.tokens = min(float(r.burst), r.tokens + (now - r.refilled) / r.every)
        r.refilled = now
        if r.tokens < 1:
            return "pause", f"too many runs: more than {r.burst} at once, then one per {r.every:g} s (rule.set rate)"
        key = r.creator_key()
        with self.lock:
            for q in self.runs_by.values():
                while q and now - q[0] > 60:
                    q.popleft()
            mine = self.runs_by.setdefault(key, collections.deque())
            if len(mine) >= CREATOR_MAX:
                return "pause", f"its maker's rules ran more than {CREATOR_MAX} times in a minute"
            if key != "user":
                others = {k: len(q) for k, q in self.runs_by.items() if k != "user" and q}
                if sum(others.values()) >= NONUSER_MAX:
                    top = max(others.values())
                    tied = [k for k, n in others.items() if n == top]
                    if len(tied) > 1:   # a tie: the one that ran last, else (still tied) nobody is paused
                        last = max(self.runs_by[k][-1] for k in tied)
                        tied = [k for k in tied if self.runs_by[k][-1] == last]
                    heaviest = tied[0] if len(tied) == 1 else None
                    if heaviest == key:
                        return "pause", (f"all sessions' rules together ran more than {NONUSER_MAX} times in a "
                                         "minute, its maker's the most")
                    return "defer", "all sessions' rules together are over their budget for now"
            mine.append(now)
        r.tokens -= 1
        return None

    def _run(self, r, value, cause, fp=None, offset=None):
        """One evaluation, and its actions if it returns any. Marks the input acted on before acting. Returns
        "deferred" when it neither ran nor marked the input (deferred, or paused by a rate or budget or a failed save:
        its caller tries the same input again later, if the rule is on)."""
        chain = tuple(cause or ()) + (r.id,)
        r.evals += 1
        out = fns.run(r.fn, value, {"now": time.time(), "rule": r.id}, fns.FUEL_RULE, fns.budget_key(r.caller()))
        if fns.is_err(out) and out["$err"]["code"] == "budget":   # its creator's twig budget: later, not never
            self._log(r, "deferred", message=out["$err"]["message"])
            return "deferred"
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
        ok = self._owner_ok(r)
        if ok is None:   # can't tell whether its maker is still there: act on nothing now, try again
            self._log(r, "deferred", message="can't read sessions.json to check who made it")
            return "deferred"
        if not ok:   # gone since its source last said something: it never acts for a new owner
            self._disable_gone(r)
            return
        if len(chain) > CHAIN_MAX:   # (marked: resumed, it doesn't run on the input that closed the loop)
            self._mark(r, fp, offset)
            self._set_state(r, "paused", f"a loop: it would be the {len(chain)}th rule in one chain of causes "
                                         f"({' -> '.join(chain[-CHAIN_MAX - 1:])}), past {CHAIN_MAX}", tell=True)
            return
        got = self._take(r)
        if got:
            if got[0] == "pause":   # not marked: resumed, it runs on this input (a stream rule loses no record)
                self._set_state(r, "paused", got[1], tell=True)
                return "deferred"   # (resumed at once, its follower still holds the input: tried again)
            self._log(r, "deferred", message=got[1], input=core.clip(value, 500))
            return "deferred"   # (not marked: the same input is tried again)
        acts = [{"cmd": c, "args": a} for c, a in actions]
        with self.lock:
            old = (r.fp, r.offset)
            self._mark(r, fp, offset)
            r.intent = {"at": core.now(), "actions": core.clip(acts, 2000), "cause": list(chain), "fp": fp,
                        "offset": offset}
        why = self._save()   # the intent, synced, before anything happens
        if why:   # not on disk: a crash now would run this input again, so nothing is done (and it isn't marked)
            with self.lock:
                r.intent = None
                r.fp, r.offset = old
            self._set_state(r, "paused", f"{why}: it acts only once its run is recorded (resume it when there is "
                                         "room)", tell=True)
            return "deferred"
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
             "source": {"watch": _spec_text(r.watch if r.watch is not None else r.raw.get("watch"))}
             if r.stream is None else {"stream": r.stream},
             "fn": r.fn_text or (fns.text(r.fn) if r.fn else None),
             "creator": {k: (r.creator or {}).get(k) for k in ("principal", "session")},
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

    def _ident(self, caller):
        """A caller's creator identity: (principal, session's canonical name, its stable id, sessions.json or
        None)."""
        if caller.principal == "session" and caller.session:
            from . import sessions
            try:
                reg = sessions.registry()
            except (OSError, ValueError):
                reg = None
            if reg is not None:
                canon = sessions.canonical_name(reg, caller.session)
                e = reg.get(canon)
                if isinstance(e, dict):
                    return "session", canon, e.get("created"), reg
        return caller.principal, caller.session, None, None

    def visible(self, caller, r, ident=None):
        """You see every rule; anyone else the rules they made (the same session, by its stable id; a rule sees
        none)."""
        if caller.is_user:
            return True
        if caller.rule is not None:
            return False
        c = r.creator or {}
        p, name, sid, reg = ident or self._ident(caller)
        if c.get("gone") or c.get("principal") != p:
            return False
        made_by = c.get("session")
        if reg is not None and made_by is not None:   # (a session renamed since: its old name leads to it)
            from . import sessions
            made_by = sessions.canonical_name(reg, made_by)
        if made_by != name:
            return False
        return c.get("sid") is None or c.get("sid") == sid

    def get(self, rid, caller):
        with self.lock:
            r = self.rules.get(rid)
        if r is None or r.removed or not self.visible(caller, r):
            raise CmdError("not_found", f"no rule {rid!r} (rule.list lists yours)")
        return r

    def new(self, caller, watch=None, stream=None, fn=None, name=None, rate=None, from_start=False):
        if caller.rule is not None:
            raise CmdError("denied", "a rule can't make rules")
        if caller.principal.startswith("plugin:"):
            raise CmdError("denied", "a plugin can't make rules of its own (its code can follow grovy itself while it "
                                     "is loaded; a rule would outlive it): make it on behalf of a caller it was given")
        if (watch is None) == (stream is None):
            raise CmdError("invalid", "a rule follows one source: watch (a watch spec) or stream (notification)")
        if stream is not None and stream not in STREAMS:
            raise CmdError("invalid", f"stream: one of {', '.join(STREAMS)}")
        spec = watches.check(self.store, watch) if watch is not None else None
        if spec is not None:   # its creator may follow it now (it is followed as the rule, on that authority)
            watches.open_spec(self.store, caller, spec, checked=True).close()
        try:
            core_ = fns.compile_fn(fn, NOTIFICATION if stream == "notification" else {}, ENV, "fn")
        except fns.FnError as e:
            raise CmdError("invalid", f"rule.new: {e}", {"errors": e.errors} if e.errors else None)
        p, sname, sid, _ = self._ident(caller)
        if p == "session" and sid is None:   # never a rule a later session of that name could take over
            raise CmdError("unavailable", f"can't tell which session {caller.session!r} is (sessions.json has no "
                                          "stable id for it, or can't be read): try again")
        creator = {"principal": p, "session": sname, "sid": sid, "cwd": caller.cwd, "claimed": caller.claimed}
        probe = Rule({"creator": creator})
        key = probe.creator_key()
        now = time.monotonic()
        with self.lock:
            live = [r for r in self.rules.values() if not r.removed]
            if len(live) >= RULES_MAX:
                raise CmdError("unavailable", f"too many rules ({RULES_MAX})")
            mine = [r for r in live if r.creator_key() == key]
            if not caller.is_user:
                if len(mine) >= PER_CREATOR:
                    raise CmdError("unavailable", f"too many rules made by {caller.describe()} ({PER_CREATOR})")
                made = self.made_by.setdefault(key, collections.deque())
                while made and now - made[0] > 3600:
                    made.popleft()
                if len(made) >= MADE_PER_HOUR:
                    raise CmdError("unavailable", f"{caller.describe()} made {MADE_PER_HOUR} rules in the last "
                                                  "hour: no more for now")
                made.append(now)
            rid = secrets.token_hex(ID_LEN // 2)
            while rid in self.rules:
                rid = secrets.token_hex(ID_LEN // 2)
            code = {"watch": spec, "fn": core_, "fn_text": fn if isinstance(fn, str) else fns.text(core_)}
            r = Rule(dict(code, id=rid, name=name, stream=stream, creator=creator, created=core.now(), state="on",
                          offset=(1 if from_start else self.store.notifications.read(None, 1)["next"])
                          if stream else None,
                          burst=(rate or {}).get("burst"), every=(rate or {}).get("every")))
            r.volatile = self._volatile(spec)
            r.log = records.RecordLog(os.path.join(self.logdir, rid + ".jsonl"), LOG_KEEP)
        os.makedirs(self.logdir, mode=0o700, exist_ok=True)
        core.atomic_write_json(self._code_path(rid), code)   # (before rules.json names it)
        with self.lock:
            self.rules[rid] = r
        self._save()
        self._log(r, "created", by=caller.describe())
        if not caller.is_user:   # a notice you can pause it from, not a consent (non-urgent, rate-limited)
            self._tell(r, f"{caller.describe()} made this rule: ⚙ → Rules to see, pause or remove it", "done")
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
        if on and r.state == "disabled":
            raise CmdError("conflict", f"disabled: {r.why}")
        if on and r.broken:   # loaded unrunnable: only on if it checks now (this grovy, these grants)
            try:
                spec, fn = self._check_code(r)
                if spec is not None:
                    watches.open_spec(self.store, r.caller(), spec, checked=True).close()
            except CmdError as e:
                raise CmdError("conflict", f"it still can't run: {e.message}")
            with self.lock:
                r.watch, r.fn, r.broken = spec, fn, None
                r.volatile = self._volatile(spec)
        if rate is not None:
            with self.lock:
                r.burst, r.every = rate.get("burst", r.burst), rate.get("every", r.every)
                r.tokens = min(r.tokens, float(r.burst))
        if name is not None:
            r.name = name
        if on is not None:
            self._set_state(r, "on" if on else "paused", None if on else f"paused by {caller.describe()}")
            if on:
                if caller.is_user:   # only your resume starts it afresh; anyone else's keeps what it has spent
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
        r.log.close()
        for p in (os.path.join(self.logdir, rid + ".jsonl"), self._code_path(rid)):
            try:
                os.unlink(p)
            except OSError:
                pass
        return {"rule": rid, "status": "removed"}

    def list(self, caller):
        with self.lock:
            todo = [r for r in self.rules.values() if not r.removed]
        ident = None if caller.is_user else self._ident(caller)
        return [self.view(r, log_from=False) for r in sorted(todo, key=lambda r: r.created or 0)
                if self.visible(caller, r, ident)]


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


RATE = {"type": "object", "additionalProperties": False, "properties": {   # (well below a creator's budget)
    "burst": {"type": "integer", "minimum": 1, "maximum": 20, "description": "runs at once"},
    "every": {"type": "number", "minimum": 1, "maximum": 86400, "description": "then one per this many seconds"}}}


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
