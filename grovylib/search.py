"""search.find: one query over everything grovy knows, answered as ranked, typed hits (docs/DESIGN.md, "Search").

A search provider is any read command that declares `search=` when it is defined (registry.search_spec): grovy's
own (session.list, page.list, command.list, machine.list, session.history.find) and any plugin's (files.find,
taskmgr.process.list, ...: grovy.define(..., search=...)). There is no list of providers beside the registry: a
plugin's provider comes and goes with its commands (unloading it removes them).

search.find calls every provider that can give one of the kinds asked for, at once, **as its own caller** through
the dispatcher (registry.call, ask=False): the grants decide per provider exactly as for a direct call, and a hit
whose first action (how to open it) the grants wouldn't allow that caller is left out. Each provider has a budget
(seconds, its declaration's, at most what is left of the call's); one that fails, is refused or doesn't answer in
time is reported in `providers` with its state, never guessed at nor silently dropped. Other machines (peers) are
asked through the usual forwarding (their own search.find), as one more provider each.

Paging is a merge of the providers' answers, each in its own order (a complete answer is sorted by score here; a
partial one, `more`, keeps the provider's order), and `next` records how many of each provider's hits the pages so
far used: the next page asks each for that many more and goes on from there, so with the same data no hit is shown
twice or skipped.

A hit: {kind, title, snippet, source (the provider command), location (the machine), score (0..1), id, data (what
it names: {session}, {path}, ...), actions: [Callable {cmd, args, label, machine?}]} (the first opens it).
"""
import base64
import copy
import hashlib
import json
import re
import threading
import time

from . import registry
from .registry import CmdError

LIMIT = 20                # hits a page holds by default
LIMIT_MAX = 200
WANT_MAX = 500            # hits asked of one provider at most (its pages so far and this one)
DEADLINE = 25.0           # seconds the whole search may take (the call's deadline is 30)
PEER_BUDGET = 8.0         # seconds another machine's search may take: a slow one can't hold up every search
USER_AT_ONCE = 3          # plugin providers running at once for you, all your searches together (of ROUTES_RUNNING)
OTHERS_AT_ONCE = 2        # ... for another caller (a session, a rule's: of plugins.OTHER_PER_CALLER)
BUSY_RETRY = 0.1          # seconds between tries when every plugin slot is taken (plugins.BUSY)
SNIPPET = 240
TITLE = 200
ACTIONS_MAX = 8
DATA_MAX = 2048           # bytes of a hit's data (JSON)
QUERY_MAX = 200
STATES = ("ok", "failed", "denied", "unavailable", "timeout", "skipped", "busy")


class Query:
    """What a provider's args(q) and hits(result, q) get: the query and helpers to score and quote what matches."""

    def __init__(self, text, want=LIMIT, path=None, cwd=None, is_user=False, kinds=None):
        self.text = text
        self.words = [w for w in text.lower().split() if w][:16]
        self.want = want            # hits it should give at most (the pages so far, this one and one more)
        self.limit = want
        self.path, self.cwd, self.is_user = path, cwd, is_user
        self.kinds = list(kinds or [])

    def match(self, title, *more):
        """How well the query matches: 0 (some word is in none of them) to 1 (the title is the query). Every word
        must be in the title or in one of `more`; one in the title counts more, at its start more still."""
        if not self.words:
            return 0.0
        t = _text(title).lower()
        rest = " ".join(_text(x) for x in more).lower()
        if t == " ".join(self.words):
            return 1.0
        total = 0.0
        for w in self.words:
            if t.startswith(w):
                s = 0.9
            elif re.search(r"(?:^|[^a-z0-9])" + re.escape(w), t):
                s = 0.8
            elif w in t:
                s = 0.7
            elif w in rest:
                s = 0.4
            else:
                return 0.0
            total += s
        return round(total / len(self.words), 3)

    def snippet(self, text, width=SNIPPET):
        """`text` on one line, around the first word of the query in it."""
        t = " ".join(_text(text).split())
        if len(t) <= width:
            return t
        low = t.lower()
        at = min([i for i in (low.find(w) for w in self.words) if i >= 0] or [0])
        start = max(0, min(at - width // 3, len(t) - width))
        return ("…" if start else "") + t[start:start + width - 2] + ("…" if start + width - 2 < len(t) else "")


def _text(x):
    if isinstance(x, str):
        return x
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        return str(x)
    if isinstance(x, list):
        return " ".join(_text(v) for v in x)
    return ""


# ------------------------------------------------------------------ providers
def providers(reg, kinds=None):
    """The search providers now: [(command name, its search spec, its depends)], in name order."""
    out = []
    for name in reg.names():
        c = reg.get(name)
        if c is None or c.search is None or name == "search.find":
            continue
        if kinds and not set(kinds) & set(c.search["kinds"]):
            continue
        out.append((name, c))
    return out


def _call_args(cmd, q):
    spec = cmd.search
    if spec["args"] is not None:
        return spec["args"](q)
    props = (cmd.args or {}).get("properties") or {}
    a = {"query": q.text}
    if "limit" in props:
        lim = props["limit"].get("maximum") if isinstance(props["limit"], dict) else None
        a["limit"] = min(q.want, lim) if isinstance(lim, int) else q.want
    return a


def _hits_of(cmd, result, q):
    """(raw hits, more) from a provider's answer."""
    spec = cmd.search
    got = spec["hits"](result, q) if spec["hits"] is not None else result
    more = False
    if isinstance(got, dict):
        more = got.get("more") is True or (isinstance(got.get("next"), str) and got.get("next") != "")
        got = got.get("hits")
    if not isinstance(got, list):
        raise CmdError("failed", "its answer has no list of hits")
    return got, more


def _hit(raw, source, kinds, machine, q, want_kinds):
    """A provider's hit, checked and filled in; None for one that isn't a hit (counted as bad) or isn't a kind
    asked for ("skip")."""
    if not isinstance(raw, dict) or not isinstance(raw.get("title"), str) or not raw["title"].strip():
        return None
    kind = raw.get("kind", kinds[0])
    if not isinstance(kind, str) or not registry.KIND_RE.fullmatch(kind):
        return None
    if want_kinds and kind not in want_kinds:
        return "skip"
    title = " ".join(raw["title"].split())[:TITLE]
    snippet = raw.get("snippet")
    snippet = q.snippet(snippet) if isinstance(snippet, str) else ""
    score = raw.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or score != score:
        score = q.match(title, snippet) or 0.1   # the provider said it matches: its fields just don't show why
    score = round(max(0.0, min(1.0, float(score))), 3)
    actions = []
    for a in raw.get("actions") or []:
        if len(actions) >= ACTIONS_MAX:
            break
        if not (isinstance(a, dict) and isinstance(a.get("cmd"), str) and registry.NAME_RE.fullmatch(a["cmd"])
                and isinstance(a.get("args", {}), dict)):
            continue
        c = {"cmd": a["cmd"], "args": a.get("args") or {}}
        if isinstance(a.get("label"), str):
            c["label"] = a["label"][:40]
        m = a.get("machine")   # (a peer's hits get theirs in _remote)
        if m is not None and m != "":
            from . import peercmds, peers
            if not peers.valid_peer(m):
                continue   # not a machine's name: an action nobody could run
            if m != peercmds.hub_name():   # (this machine by its own name: a call here, as if it named none)
                c["machine"] = m
        actions.append(c)
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    try:
        if len(json.dumps(data)) > DATA_MAX:
            data = {}
    except (TypeError, ValueError):
        data = {}
    hid = raw.get("id") if isinstance(raw.get("id"), str) and raw["id"] else f"{kind}:{title}"
    return {"kind": kind, "title": title, "snippet": snippet, "score": score, "source": source,
            "location": machine, "id": hid[:300], "data": data, "actions": actions}


def _key(h):
    return (-h["score"], h["kind"], h["title"], h["location"] or "", h["source"], h["id"])


class Slots:
    """Plugin providers running at once, per caller, across all of that caller's searches (yours too: one search, or
    a search typed letter by letter, must never take every plugin slot, plugins.ROUTES_RUNNING, from the phone and the
    sessions). A provider waits for one within its budget; a free one goes to the waiter whose time ends first, so a
    long walk (files.find) can't make a short provider time out."""

    def __init__(self):
        self.cond = threading.Condition()
        self.held, self.waiting, self.seq = {}, {}, 0

    def acquire(self, key, cap, end):
        with self.cond:
            self.seq += 1
            me = (end, self.seq)
            w = self.waiting.setdefault(key, [])
            w.append(me)
            try:
                while not (self.held.get(key, 0) < cap and min(w) == me):
                    left = end - time.monotonic()
                    if left <= 0:
                        return False
                    self.cond.wait(left)
                self.held[key] = self.held.get(key, 0) + 1
                return True
            finally:
                w.remove(me)
                if not w and self.waiting.get(key) is w:
                    del self.waiting[key]
                self.cond.notify_all()

    def release(self, key):
        with self.cond:
            n = self.held.get(key, 1) - 1
            if n > 0:
                self.held[key] = n
            else:
                self.held.pop(key, None)
            self.cond.notify_all()


SLOTS = Slots()


class Running:
    """The plugin providers still running for a caller (its key in SLOTS), its earlier searches' included: one that
    hasn't returned yet (hung past its budget) isn't started again, it is `busy`, so it can't pile up threads."""

    def __init__(self):
        self.lock = threading.Lock()
        self.now = set()

    def start(self, key):
        with self.lock:
            if key in self.now:
                return False
            self.now.add(key)
            return True

    def done(self, key):
        with self.lock:
            self.now.discard(key)


RUNNING = Running()


def _slot_of(caller):
    """(whose share, how many at once) of SLOTS a caller's plugin providers take."""
    if caller.is_user:
        return "user", USER_AT_ONCE
    from . import plugins
    return plugins._slot_key(caller), OTHERS_AT_ONCE


class Run:
    """One provider's run: its thread, and what it found (or why not)."""

    def __init__(self, pid, source, kinds, machine, budget, live, fn):
        self.pid, self.source, self.kinds, self.machine = pid, source, kinds, machine
        self.budget, self.live, self.fn = budget, live, fn
        self.state, self.error, self.hits, self.more, self.bad, self.ms = None, None, [], False, 0, None
        self.thread = self.out = None
        self.slot, self.slot_lock = None, threading.Lock()   # the SLOTS key it holds, until its end or its answer

    def take_slot(self, key):
        with self.slot_lock:
            self.slot = key

    def give_slot(self):
        """Give its SLOTS slot back (once): when it answers, or when its time is up (find() reports it `timeout`
        then; a plugin that ignores call.deadline runs on in the plugin host, bounded by that host's own caps)."""
        with self.slot_lock:
            key, self.slot = self.slot, None
        if key is not None:
            SLOTS.release(key)


def _state_of(e):
    return {"denied": "denied", "unavailable": "unavailable"}.get(e.code, "failed")


def find(call):
    st, reg, a, caller = call.store, call.store.registry, call.args, call.caller
    text = " ".join(a["query"].split())
    if not text:
        raise CmdError("invalid", "search.find: query is empty")
    kinds = list(dict.fromkeys((a.get("kinds") or []) + ([a["kind"]] if a.get("kind") else [])))
    limit = a["limit"]
    machines = a.get("machines")
    fp = _fingerprint(text, kinds, a.get("path"), machines, caller.cwd)
    used, ordered = _cursor(a.get("after"), fp)
    from . import peercmds
    here = peercmds.hub_name()
    t0 = time.monotonic()
    wait = getattr(caller, "wait", None)
    total = DEADLINE if not isinstance(wait, (int, float)) or isinstance(wait, bool) or wait <= 0 else \
        max(1.0, min(DEADLINE, wait - 1.5))
    end_all = t0 + total
    runs, status = [], []

    def want_of(pid):
        return min(WANT_MAX, used.get(pid, 0) + limit + 1)

    if machines is None or here in machines:
        for name, cmd in providers(reg, kinds):
            pid = name
            q = Query(text, want_of(pid), a.get("path"), caller.cwd, caller.is_user, kinds)
            runs.append(Run(pid, name, cmd.search["kinds"], here, cmd.search["budget"], bool(cmd.depends),
                            _local(st, reg, name, cmd, q, caller, kinds, here)))
    ps = peercmds._peers(st)
    reach = ps is not None and not peercmds.forwarded(caller)   # (a forwarded call isn't forwarded on: one hop)
    if reach:
        for p in sorted(ps.peers.values(), key=lambda p: p.name):
            if machines is not None and p.name not in machines:
                continue
            pid = "@" + p.name
            runs.append(Run(pid, "search.find", ["*"], p.name, PEER_BUDGET, False,
                            _remote(st, reg, p, text, kinds, a.get("path"), want_of(pid), caller)))
    for m in sorted(set(machines or ()) - {here} - (set(ps.peers) if reach else set())):   # said, never just empty
        known_there = ps is not None and ps.get(m) is not None
        status.append({"source": "search.find", "machine": m, "kinds": ["*"], "state": "unavailable", "hits": 0,
                       "more": False, "live": False, "ms": 0,
                       "error": "a call from another machine isn't forwarded to a third" if known_there
                       else f"no machine named {m!r} (see machine.list)"})
    for r in runs:
        r.end = min(end_all, t0 + r.budget)
    for r in sorted(runs, key=lambda r: (r.end, r.pid)):   # the short ones first: they wait least for a slot
        r.thread = threading.Thread(target=_go, args=(r,), daemon=True, name=f"grovy-search-{r.pid}"[:60])
        r.thread.start()
    for r in runs:
        r.thread.join(max(0.0, r.end - time.monotonic()))
        out = r.out   # (once: a late answer can't change it under the merge)
        if out is None:
            r.give_slot()   # its time is up: the slot is for the next provider (its thread runs on: RUNNING)
            r.state, r.error, r.ms = "timeout", f"no answer in {r.end - t0:.1f}s (its budget)", int((r.end - t0) * 1000)
        else:
            r.hits, r.more, r.bad, r.state, r.error, r.ms = out
    hits, nxt = _merge(reg, st, caller, runs, used, ordered, limit, fp)
    for r in sorted(runs, key=lambda r: (r.machine != here, r.machine, r.source)):
        s = {"source": r.source, "machine": r.machine, "kinds": r.kinds, "state": r.state, "hits": len(r.hits),
             "more": r.more, "live": r.live, "ms": r.ms}
        if r.error:
            s["error"] = str(r.error)[:500]
        if r.bad:
            s["bad_hits"] = r.bad
        status.append(s)
    status.sort(key=lambda s: (s["machine"] != here, s["machine"] or "", s["source"]))
    known = sorted({k for name, c in providers(reg) for k in c.search["kinds"]})
    return {"query": text, "hits": hits, "next": nxt, "providers": status, "kinds": known, "here": here}


def _go(r):
    """The provider's run, on its own thread. It only ever publishes one tuple (r.out), read once by find() when the
    run is over or its time is up: an answer coming after that changes nothing."""
    t = time.monotonic()
    try:
        hits, more, bad, state, error = r.fn(r)
    except CmdError as e:
        hits, more, bad, state, error = [], False, 0, _state_of(e), e.message
    except Exception as e:   # a provider's (a plugin's) bug: that provider's failure, never the search's
        hits, more, bad, state, error = [], False, 0, "failed", f"{type(e).__name__}: {e}"
    r.out = (hits, more, bad, state, error, int((time.monotonic() - t) * 1000))


NO_ASK = "and a search can't wait for your OK: the provider needs a grant that allows it"


def _call_waiting(st, reg, name, args, c, end, **kw):
    """reg.call, tried again while every plugin slot is taken (plugins.BUSY) and its time isn't up."""
    from . import plugins
    while True:
        try:
            return reg.call(st, name, args, c, **kw)
        except CmdError as e:
            if e.code != "unavailable" or not str(e.message).startswith(plugins.BUSY) \
                    or time.monotonic() + BUSY_RETRY >= end:
                raise
        time.sleep(BUSY_RETRY)


def _local(st, reg, name, cmd, q, caller, kinds, here):
    def fn(r):
        args = _call_args(cmd, q)
        if args is None:
            return [], False, 0, "skipped", "nothing to ask it for this query"
        c = copy.copy(caller)
        c.deadline = r.end   # a plugin's call.deadline: its walk ends in time
        mark = None
        if cmd.owner.startswith("plugin:"):
            key, cap = _slot_of(caller)
            mark = (key, name)
            if not RUNNING.start(mark):
                return [], False, 0, "busy", ("still running from an earlier search of yours (it didn't answer in "
                                              "its budget): not started again until it returns")
            try:
                if not SLOTS.acquire(key, cap, r.end):
                    raise CmdError("unavailable", f"no plugin slot was free in its budget (at most {cap} of your "
                                                  "providers run at once, all your searches together)")
                r.take_slot(key)
            except BaseException:
                RUNNING.done(mark)
                raise
        try:
            result = _call_waiting(st, reg, name, args, c, r.end, ask=False, no_ask=NO_ASK)
        finally:
            r.give_slot()
            if mark is not None:
                RUNNING.done(mark)
        raw, more = _hits_of(cmd, result, q)
        return _checked(raw, name, cmd.search["kinds"], here, q, kinds, more)
    return fn


def _checked(raw, source, pkinds, machine, q, kinds, more):
    out, bad = [], 0
    for x in raw[:WANT_MAX]:
        h = _hit(x, source, pkinds, machine, q, kinds)
        if h is None:
            bad += 1
        elif h != "skip":
            out.append(h)
    return out, more or len(raw) > WANT_MAX, bad, "ok", None


def _remote(st, reg, p, text, kinds, path, want, caller):
    def fn(r):
        status = p.status()
        if status.get("state") != "online":
            raise CmdError("unavailable", f"{p.name} is {status.get('state')}"
                           + (f": {status['error']}" if status.get("error") else ""))
        args = {"query": text}
        if kinds:
            args["kinds"] = kinds
        if path:
            args["path"] = path
        raw, nxt, bad_providers = [], None, []
        while True:   # its pages, LIMIT_MAX hits each, until `want` (more than one page: WANT_MAX is more)
            c = copy.copy(caller)
            c.wait = max(1.0, r.end - time.monotonic())   # the forwarded call's own deadline (peercmds.deadline)
            page = dict(args, limit=min(LIMIT_MAX, want - len(raw)))
            if nxt is not None:
                page["after"] = nxt
            got = reg.call(st, "search.find", page, c, ask=False, no_ask=NO_ASK, machine=p.name)
            if not isinstance(got, dict) or not isinstance(got.get("hits"), list):
                raise CmdError("failed", f"{p.name}: its search answered something else")
            raw += got["hits"][:LIMIT_MAX]
            if nxt is None:   # (what it couldn't search: its first page says)
                bad_providers = [s for s in got.get("providers") or [] if isinstance(s, dict) and s.get("state") != "ok"]
            nxt = got.get("next") if isinstance(got.get("next"), str) and got.get("next") else None
            if nxt is None or len(raw) >= want or not got["hits"] or time.monotonic() >= r.end:
                break
        q = Query(text, want)
        hits, bad = [], 0
        for x in raw[:WANT_MAX]:
            h = _hit(x, "search.find", ["*"], p.name, q, kinds)
            if h is None:
                bad += 1
                continue
            if h == "skip":
                continue
            if isinstance(x.get("source"), str) and registry.NAME_RE.fullmatch(x["source"]):
                h["source"] = x["source"]   # the provider there
            for act in h["actions"]:
                act["machine"] = p.name   # it runs there (the peer's own hits name no machine: its own)
            hits.append(h)
        more = nxt is not None
        error = None
        if bad_providers:   # (said, not hidden: what the other machine couldn't search)
            error = "there: " + "; ".join(f"{s.get('source')} {s.get('state')}" for s in bad_providers[:10])
        return hits, more, bad, "ok", error
    return fn


# ------------------------------------------------------------------ paging
def _fingerprint(text, kinds, path, machines, cwd=None):
    # (cwd: where files are looked for without a path; another folder is another search)
    raw = json.dumps([text.lower(), sorted(kinds), path, sorted(machines) if machines is not None else None, cwd])
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _cursor(after, fp):
    """(how many hits of each stream the pages so far used, the streams those pages took in our order)."""
    if after is None:
        return {}, set()
    try:
        c = json.loads(base64.urlsafe_b64decode(after.encode() + b"=" * (-len(after) % 4)))
        if not isinstance(c, dict) or not isinstance(c.get("n"), dict):
            raise ValueError
    except (ValueError, TypeError):
        raise CmdError("invalid", "search.find: after isn't a next this search gave")
    if c.get("q") != fp:
        raise CmdError("invalid", "search.find: after is the next of another search (query, kinds, path, machines "
                                  "or folder changed): start again without it")
    used = {k: v for k, v in c["n"].items() if isinstance(k, str) and isinstance(v, int) and 0 <= v <= WANT_MAX}
    ordered = {k for k in c.get("s") or [] if isinstance(k, str)} if isinstance(c.get("s"), list) else set()
    return used, ordered


def _merge(reg, st, caller, runs, used, ordered, limit, fp):
    """The page: the providers' hits merged (each stream from where the pages before stopped), the next cursor.
    A stream keeps the order its first page had: ours (sorted by score) if it was complete then, else the provider's
    (its ranking), recorded in the cursor; one that becomes complete (or partial) between pages isn't reordered, so
    no hit is shown twice or skipped."""
    streams, mine = {}, set()
    for r in runs:
        hs = r.hits if r.state == "ok" else []
        start = used.get(r.pid, 0)
        if (r.pid in ordered) if start else not r.more:
            hs = sorted(hs, key=_key)
            mine.add(r.pid)
        streams[r.pid] = (hs, start, r.more)
    pos = {pid: start for pid, (hs, start, _) in streams.items()}
    out, seen, checker = [], set(), Checker(reg, st, caller)
    while len(out) < limit:
        best = None
        for pid in sorted(streams):
            hs = streams[pid][0]
            if pos[pid] < len(hs) and (best is None or _key(hs[pos[pid]]) < _key(streams[best][0][pos[best]])):
                best = pid
        if best is None:
            break
        h = streams[best][0][pos[best]]
        pos[best] += 1
        k = (h["location"], h["kind"], h["id"])
        if k in seen or not checker.keep(h):
            continue
        seen.add(k)
        out.append(h)
    n = {pid: pos[pid] for pid in streams if pos[pid]}
    # more: hits left in a stream, or a provider that said it has more and gave some past where we were (one that
    # gave nothing new can't go deeper: asking again would only give empty pages)
    more = any(pos[pid] < len(hs) or (m and len(hs) > start and pos[pid] < WANT_MAX)
               for pid, (hs, start, m) in streams.items())
    nxt = None
    if more:
        c = {"q": fp, "n": n, "s": sorted(pid for pid in mine if pid in n)}
        nxt = base64.urlsafe_b64encode(json.dumps(c, separators=(",", ":")).encode()).decode()
        nxt = nxt.rstrip("=")
    return out, nxt


class Checker:
    """Whether a hit may be shown to the caller: its first action (how to open it) is one the grants allow it to
    run; its other actions the grants refuse are taken off. You pass. An action on another machine (every action of
    that machine's hits) is decided here too, as peercmds.forward would decide that call before sending it (the
    machine's resources: pc:a, pc), besides there: this machine's grants for the caller bind what it sees of others."""

    def __init__(self, reg, st, caller):
        self.reg, self.st, self.caller = reg, st, caller
        self.memo = {}

    def decision(self, act):
        k = json.dumps([act["cmd"], act["args"], act.get("machine")], sort_keys=True)
        if k in self.memo:
            return self.memo[k]
        from . import peercmds
        if act.get("machine") and act["machine"] != peercmds.hub_name():
            self.memo[k] = self._there(act)
        else:
            cmd = self.reg.get(act["cmd"])
            if cmd is None:
                self.memo[k] = "deny"
            else:
                try:
                    c, resources = self.reg._prepare(self.st, cmd, dict(act["args"]), self.caller)
                    if cmd.user_only or any(act["args"].get(k) not in (None, False) for k in cmd.user_only_args):
                        self.memo[k] = "deny"
                    else:
                        self.memo[k] = self.reg.decide(self.st, self.caller, act["cmd"], resources, c)[0]
                except CmdError:
                    self.memo[k] = "deny"
        return self.memo[k]

    def _there(self, act):
        from . import peercmds
        name, args = act["cmd"], dict(act["args"])
        try:
            peercmds.refusal(self.reg, name, args, self.caller)   # what forward refuses before any grant
            r = peercmds.route(self.st, name, args, act["machine"])
            if r is None:
                return "deny"
            return self.reg.decide(self.st, self.caller, name, r[2], registry.Call(self.st, name, args, self.caller))[0]
        except CmdError:
            return "deny"

    def keep(self, h):
        if self.caller.is_user:
            return True
        acts = h["actions"]
        if acts and self.decision(acts[0]) != "allow":
            return False
        h["actions"] = acts[:1] + [x for x in acts[1:] if self.decision(x) != "deny"]
        return True


# ------------------------------------------------------------------ watch
def depends(reg, args, caller=None):
    """What a watch over search.find is recomputed on: every provider's own keys (formatted with the arguments it
    would get, for this caller: files below its cwd), and `command` (providers come and go: the watch computes these
    again each time it is recomputed, objects._redepend). A provider without any can't make it change: its `live`
    is false in the answer."""
    keys = {"command", "peers"}
    kinds = (args.get("kinds") or []) + ([args["kind"]] if args.get("kind") else [])
    q = Query(" ".join(str(args.get("query") or "").split()), LIMIT, args.get("path"),
              getattr(caller, "cwd", None), bool(getattr(caller, "is_user", False)), kinds)
    for name, cmd in providers(reg, kinds):
        dep = cmd.depends
        try:
            pargs = _call_args(cmd, q) or {}
            ks = dep(pargs) if callable(dep) else dep
            for k in ks or []:
                try:
                    keys.add(k.format_map(pargs))
                except (KeyError, ValueError, IndexError, AttributeError):
                    continue
        except Exception:
            continue
    return sorted(keys)


# ------------------------------------------------------------------ grovy's own providers
def _session_hits(result, q):
    out = []
    for s in result if isinstance(result, list) else []:
        if not isinstance(s, dict) or not isinstance(s.get("name"), str):
            continue
        goal = s.get("goal")
        goal = goal if isinstance(goal, str) else (goal.get("text") if isinstance(goal, dict) else None)
        issue = s.get("issue") if isinstance(s.get("issue"), dict) else {}
        score = q.match(s["name"], s.get("cwd"), goal, s.get("activity"), s.get("last_error"), issue.get("branch"))
        if not score:
            continue
        bits = [s.get("state"), s.get("cwd"), goal or s.get("activity")]
        out.append({"kind": "session", "title": s["name"], "score": score, "id": "session:" + s["name"],
                    "snippet": " · ".join(b for b in bits if isinstance(b, str) and b),
                    "data": {"session": s["name"]},
                    "actions": [{"label": "open", "cmd": "session.get", "args": {"session": s["name"]}}]})
    return out


SESSIONS = {"kinds": ["session"], "args": lambda q: {}, "hits": _session_hits, "budget": 3}


def _page_hits(result, q):
    out = []
    for p in result if isinstance(result, list) else []:
        if not isinstance(p, dict) or not isinstance(p.get("id"), str):
            continue
        title = p.get("title") or p.get("name") or p["id"]
        where = f"{p.get('session')}/{p.get('name')}"
        score = q.match(title, where)
        if score:
            out.append({"kind": "page", "title": title, "score": score, "id": "page:" + p["id"],
                        "snippet": f"{where} · v{p.get('version')}", "data": {"page": p["id"], "session": p.get("session")},
                        "actions": [{"label": "details", "cmd": "page.get", "args": {"page": p["id"]}}]})
    return out


PAGES = {"kinds": ["page"], "args": lambda q: {}, "hits": _page_hits, "budget": 3}


def _command_hits(result, q):
    out = []
    for c in result if isinstance(result, list) else []:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str):
            continue
        spaced = c["name"].replace(".", " ")
        score = q.match(c["name"], spaced, c.get("doc"))
        if score:
            out.append({"kind": "command", "title": c["name"], "score": score * 0.7, "id": "command:" + c["name"],
                        "snippet": c.get("doc") or "", "data": {"command": c["name"]},
                        "actions": [{"label": "help", "cmd": "command.get", "args": {"name": c["name"]}}]})
    return out


COMMANDS = {"kinds": ["command"], "args": lambda q: {}, "hits": _command_hits, "budget": 3}


def _machine_hits(result, q):
    from . import peercmds
    here = peercmds.hub_name()
    out = []
    for m in result if isinstance(result, list) else []:
        if not isinstance(m, dict) or not isinstance(m.get("name"), str):
            continue
        score = q.match(m["name"], "machine", m.get("state"))
        if score:
            act = {"label": "details", "cmd": "machine.get", "args": {}}
            if m["name"] != here and not m.get("here"):
                act["machine"] = m["name"]
            out.append({"kind": "machine", "title": m["name"], "score": score, "id": "machine:" + m["name"],
                        "snippet": " · ".join(x for x in (m.get("state"), "this machine" if m.get("here") else None)
                                              if isinstance(x, str)),
                        "data": {"machine": m["name"]}, "actions": [act]})
    return out


MACHINES = {"kinds": ["machine"], "args": lambda q: {}, "hits": _machine_hits, "budget": 3}

MESSAGE_TYPES = {"UserPromptSubmit": ("prompt", "you"), "Stop": ("last_assistant_message", "Claude"),
                 "Steered": ("prompt", "you (steering)")}


def history_find(call):
    """session.history.find: the prompts and replies still in memory (store.HISTORY events a session) that match."""
    from .corecmds import _sees_all_of
    st, a = call.store, call.args
    q = Query(" ".join(a["query"].split()), a["limit"])
    if not q.words:
        raise CmdError("invalid", "session.history.find: query is empty")
    sees = _sees_all_of(call.caller)
    with st.lock:   # only copies under the lock; the matching is done after
        names = [n for n in st.sessions if sees is True or n == sees]
        evs = {n: list(st.events.get(n, ())) for n in names}
    out = []
    for name in sorted(evs):
        for r in reversed(evs[name]):
            t = MESSAGE_TYPES.get(r.get("type"))
            d = r.get("data") if isinstance(r.get("data"), dict) else {}
            if t is None or d.get("agent_id") or d.get("injected"):
                continue
            text = d.get(t[0])
            if not isinstance(text, str):
                continue
            score = q.match("", text)
            if not score:
                continue
            out.append({"kind": "message", "title": f"{name} · {t[1]}", "score": round(score * 0.9, 3),
                        "id": f"message:{name}:{r.get('id')}", "snippet": q.snippet(text),
                        "data": {"session": name, "event": r.get("id"), "ts": r.get("ts")},
                        "actions": [{"label": "open", "cmd": "session.history.get",
                                     "args": {"session": name, "q": q.text[:200]}}]})
    out.sort(key=lambda h: (-h["score"], -(h["data"].get("ts") or 0), h["id"]))
    return {"hits": out[:a["limit"]], "more": len(out) > a["limit"]}


QUERY = {"type": "string", "minLength": 1, "maxLength": QUERY_MAX, "description": "words to look for (all of them)"}


def define(reg):
    reg.define("session.history.find", history_find, {"type": "object", "required": ["query"], "properties": {
                   "query": QUERY,
                   "limit": {"type": "integer", "minimum": 1, "maximum": WANT_MAX, "default": 50}}},
               read=True, depends=["session"], positional=["query"], search={"kinds": ["message"], "budget": 3},
               columns=["title", "snippet"],
               doc="Prompts and replies containing every word of query, in the recent history of the sessions "
                   "whose conversation you may see (yours and a session's own), newest first among equals. Older "
                   "ones: session.history.get --q.")
    reg.define("search.find", find, {"type": "object", "required": ["query"], "properties": {
                   "query": QUERY,
                   "kind": {"type": "string", "maxLength": 32, "description": "only hits of this kind (as kinds)"},
                   "kinds": {"type": "array", "maxItems": 32, "items": {"type": "string", "maxLength": 32},
                             "description": "only hits of these kinds (session, message, command, file, process, "
                                            "page, machine, ...: the answer's `kinds` lists those there are)"},
                   "limit": {"type": "integer", "minimum": 1, "maximum": LIMIT_MAX, "default": LIMIT,
                             "description": "hits on this page at most"},
                   "after": {"type": "string", "maxLength": 4096,
                             "description": "the next of the page before: go on from there"},
                   "path": {"$ref": "grovy:path", "description": "where to look for files by name (default: where "
                                                                 "the CLI runs; the phone: your home folder)"},
                   "machines": {"type": "array", "maxItems": 64, "items": {"type": "string", "maxLength": 64},
                                "description": "only these machines (this one's name included for its own hits); "
                                               "default: this one and every other machine it reaches"}}},
               read=True, positional=["query"], depends=lambda args, caller=None: depends(reg, args, caller), every=2,
               columns=["kind", "title", "snippet", "location"],
               doc="Search everything grovy knows at once: sessions, their recent messages, commands, files by name, "
                   "processes, transfers, HTTP servers, pages, machines, and whatever plugins add. Ranked, typed hits "
                   "{kind, title, snippet, source, location, score, data, actions} (actions[0] opens it), a page at a "
                   "time (next: pass it as after), and each provider's state (ok, failed, denied, unavailable, "
                   "timeout, skipped, busy): one that fails is said, never left out silently. Every provider runs as you, "
                   "under your grants.")
    reg.get("search.find").cwd_dependent = True   # a watch is per folder too (objects.watch_command)
