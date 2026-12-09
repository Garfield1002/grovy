"""Jobs: work that outlives the call that started it (docs/commands.md §3, "A job is composed, not primitive").

A helper for plugins, built only from the plugin Api's objects (`grovy.jobs(noun, run)`, grovylib/plugins.py), not a
primitive: a job is a **record** (persisted in the plugin's data_dir), a **cell** with its state, a **stream** of log
records, a **promise** of its result and a **Callable** that cancels it:

    jobs = grovy.jobs("transfer", run, cleanup=None, running=2, prefix=None, cancel_verb="cancel", present=None,
                      on_interrupted=None)
    jobs.new(call, args, progress={...}, context=None, private=None, owned=())
        -> {transfer: ID, state: its cell, log, result: its promise, cancel, watch}
    jobs.get(call, ID) / jobs.list(call) / jobs.cancel(call, ID) / jobs.remove(call, ID)

`context`: any Python object, kept in memory only and handed to run as ctx.context (a live object the job needs:
the call itself, to re-check its authority with grovy.authorize/authorized as it goes). A restart ends the job
(interrupted), so nothing ever runs without it.
`run(ctx)` runs on a thread of the helper's own (never the caller's connection, never a plugin slot: a caller that
disconnects leaves it running), at most `running` jobs at once, the rest `queued`. ctx.args, ctx.id; ctx.progress(**f)
(merged into the record; watchers hear at most every PUBLISH s, the last of a burst at the end of that interval,
and at once at the end); ctx.progress_now(**f) (the same, written to disk before it returns: what a restart must
know, such as the id of a process the job started); ctx.private (what new() was given as `private`: in memory only,
never saved or shown, so gone after a restart: secrets, the caller's call); ctx.log(record) (one JSON line on the log stream); ctx.cancelled() / ctx.check() (raises
Cancelled once cancel was asked, or the plugin was unloaded); ctx.partial_name(name) / ctx.partial(path) /
ctx.settled(*paths) (a path, named by partial_name, the job has just created and that is a partial output until it is
settled: removed if grovyd restarts before; nothing else is ever removed). It returns the result (the job is `done`, the promise resolved with its final view), or raises
JobFailed(message, data, code="failed") (`failed`, data merged into the record, the error and the promise's rejection
with that code: conflict for something in the way, as the files commands say it), Cancelled (`cancelled`); anything else is `failed`.

States: queued -> running -> done | failed | cancelled, or interrupted. **At most once**: a job queued or running when
grovyd stopped is `interrupted` at the next start, never resumed or re-run; the paths it gave ctx.partial() that still
exist are removed (cleanup(record, paths) instead, if given). Its pending promise is rejected and its open log stream
failed by grovy's own restart rules (objects.py); its cell is gone (the record has no `state` handle after that).

Options: prefix, the commands' prefix when it isn't the noun (http's servers: noun "server", commands
http.server.get / .stop; also the invalidation keys PREFIX and PREFIX:ID); cancel_verb (its Callable's verb);
present(view, record), the view as the plugin shows it (its own state names, say), for every reader alike;
running_owner, the most of one owner's running at once (fairness: the rest of theirs wait, others' start); user_free,
the user's own never wait and don't count against `running` (an interactive download isn't queued behind sessions');
on_interrupted(record), called once for each job that was queued or running when grovyd stopped, as the next start
marks it interrupted (`was`: the state it had), before that is saved: to undo what the job left running (a process);
kept, the most records one owner keeps (a history: at new(), once it is sure to go ahead, the oldest finished ones go
first, rather than a refusal; their handles and owned objects aren't removed, they expire EVICTED_TTL later).
new()'s `owned`: more objects of the job's (streams...: anything with .remove()) removed with its record.
A job that ends after its plugin was unloaded (grovyd going) leaves its record as it was: the next start says
interrupted, as if it had stopped with grovyd.

Who: a job is owned by its caller's principal (Api.principal: a session of this machine by its stable id, a rule by
its creator; a caller another machine forwards, as its hub attests it: a hub's session by its name). Only the owner and you see, cancel or remove it; for anyone else it doesn't exist (not_found), as with rules.
Finished jobs are kept KEEP seconds, then dropped; an owner other than you may hold OWNED_MAX records (ACTIVE_MAX
queued or running).
"""
import json
import os
import re
import secrets
import stat
import threading
import time

from . import core
from .registry import CmdError

STATES = ("queued", "running", "done", "failed", "cancelled", "interrupted")
ENDED = ("done", "failed", "cancelled", "interrupted")
PUBLISH = 0.25          # seconds between two progress messages to watchers (the end is always told at once)
SAVE_EVERY = 2.0        # seconds between two writes of jobs.json for progress alone (state changes: at once)
KEEP = 7 * 24 * 3600    # seconds a finished job's record is kept
OWNED_MAX = 200         # records one owner other than you may hold (finished included: remove them)
ACTIVE_MAX = 8          # jobs one owner other than you may have queued or running
RUNNING = 2             # jobs of one kind running at once (the others wait, queued)
EVICTED_TTL = 3600      # seconds the handles of a record `kept` pushed out stay readable (then expire)
LOG_MAX = 8 << 20       # bytes of log records one job writes; past it, records are dropped (the record says so)


class JobFailed(Exception):
    """The job failed: `code` is the error code its record and promise give (failed, or conflict, invalid...: the
    commands' own codes, so a job reads like a call that failed the same way)."""

    def __init__(self, message, data=None, code="failed"):
        super().__init__(message)
        self.message, self.data, self.code = str(message), data, code if isinstance(code, str) else "failed"


class Cancelled(Exception):
    pass


def unknown(reason):
    """Known<T>'s other half: we don't know (yet), and why."""
    return {"$unknown": {"reason": reason}}


class Ctx:
    """What run(ctx) gets. raise ctx.Failed(message, data) / ctx.Cancelled() from it."""
    Failed, Cancelled = JobFailed, Cancelled

    def __init__(self, jobs, job):
        self._jobs, self._job = jobs, job
        self.id, self.args, self.owner = job["id"], job["args"], job["owner"]
        self.context = (jobs.live.get(job["id"]) or {}).get("context")   # jobs.new(context=): in memory only

    def cancelled(self):
        """Cancel was asked, or the plugin was unloaded (its grovyd is going: stop; the record is left as it was,
        so the next start says interrupted)."""
        return self._job["id"] in self._jobs.cancelling or self._jobs.api._dead

    def check(self):
        if self.cancelled():
            raise Cancelled()

    def progress(self, **fields):
        self._jobs._progress(self._job, fields)

    def progress_now(self, **fields):
        """progress(), with the record written to disk before it returns (not only every SAVE_EVERY seconds)."""
        self._jobs._progress(self._job, fields, save=True)

    @property
    def private(self):
        with self._jobs.lock:
            return (self._jobs.live.get(self.id) or {}).get("private")

    def log(self, record):
        self._jobs._log(self._job, record)

    def partial_name(self, name):
        """The name a partial output of this job must have (beside `name`, in the same folder): what partial()
        takes and what a restart's cleanup removes, never anything else. Unique within the job (a counter): two
        names sharing their first 110 characters, written at once (a transfer's batch), never take the same one."""
        with self._jobs.lock:
            self._jobs.named += 1
            n = self._jobs.named
        short = os.fsencode(name)[:110].decode(errors="ignore") if isinstance(name, str) else name[:110]
        return f".{short}~{n:x}{self._jobs.suffix(self.id)}"   # (110 bytes: within NAME_MAX whatever the name)

    def partial(self, path):
        """`path` (named partial_name(...)) exists now and is a partial output until settled(path): call it right
        after creating it. Removed if grovyd restarts first."""
        self._jobs._partial(self._job, [path], True)

    def settled(self, *paths):
        """These paths are no partial outputs any more (placed under their own names, or removed): several at once
        cost one journal write."""
        if paths:
            self._jobs._partial(self._job, paths, False)


class Jobs:
    def __init__(self, api, noun, run, cleanup=None, running=RUNNING, keep=KEEP, prefix=None, cancel_verb="cancel",
                 present=None, folder=None, on_interrupted=None, kept=None, running_owner=None, user_free=False):
        self.api, self.noun, self.run, self.cleanup_fn = api, noun, run, cleanup
        self.on_interrupted, self.kept = on_interrupted, kept
        self.running_max, self.keep = running, keep
        # running_owner: at most this many of one owner's running at once (the others queued, so one owner can't
        # hold every slot); user_free: yours are never queued behind anyone's and don't count against `running`
        self.running_owner, self.user_free = running_owner, bool(user_free)
        # prefix: the commands' (and invalidation keys') prefix, PREFIX.get / PREFIX.CANCEL_VERB (default: noun);
        # present(view, record): the view as the plugin shows it (every reader: commands, the cell, the promise)
        self.prefix, self.cancel_verb, self.present = prefix or noun, cancel_verb, present
        self.publish_lock = threading.Lock()   # (taken before self.lock, never inside it)
        self.trailing = set()   # ids with a publish to watchers scheduled (the last progress is always told)
        # folder: where its records and journals live (Api.jobs: the plugin's data_dir for its first kind of job, a
        # folder of their own for any other: two kinds sharing jobs.json would overwrite each other's records)
        self.dir = folder or api.data_dir()
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(self.dir, "jobs.json")
        self.lock = threading.RLock()   # (re-entered: _expire forgets a job's files under it)
        self.save_lock = threading.Lock()
        self.jobs = {}          # id -> record (JSON)
        self.live = {}          # id -> {"cell", "stream", "promise"} for jobs of this run of grovyd
        self.cancelling = set()
        self.running = 0
        self.owner_running = {}   # owner -> jobs of theirs running now that count against `running`
        self.counted = set()      # ids running that count against `running`
        self.published = {}     # id -> monotonic of the last message to watchers
        self.saved = 0.0
        self.pending_save = False
        self.reserved = {}      # owner -> new() calls between their cap check and their record (caps hold)
        self.inflight = {}      # id -> {"fd": the journal's descriptor, "paths": [partial outputs now]}
        self.named = 0          # partial names given (ctx.partial_name: each one unique)
        self._load()

    # ------------------------------------------------------------ persistence
    def _journal(self, jid):
        return os.path.join(self.dir, f"{jid}.partial")

    @staticmethod
    def suffix(jid):
        return f".grovy-{jid}.part"

    def _read_records(self):
        """jobs.json's records. One that can't be read is kept aside (jobs.json.unreadable-TIME, never overwritten
        silently), logged, and grovyd starts with none."""
        try:
            with open(self.path, "rb") as f:
                data = json.loads(f.read())
            if not isinstance(data, list):
                raise ValueError("not a list")
            return data
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            aside = f"{self.path}.unreadable-{int(time.time())}"
            try:
                os.replace(self.path, aside)
            except OSError:
                aside = None
            self.api.log(f"{self.noun}: {self.path} unreadable ({e}): its records are lost"
                         + (f" (kept as {aside})" if aside else ""))
            return []

    def _load(self):
        data = self._read_records()
        now = time.time()
        for j in data:
            if not isinstance(j, dict) or not isinstance(j.get("id"), str) or j.get("state") not in STATES:
                continue
            if j["state"] not in ENDED:   # it was queued or running when grovyd stopped: at most once
                was = j["state"]
                j["state"], j["ended"] = "interrupted", now
                j["error"] = {"code": "failed", "message": "interrupted: grovyd restarted before it finished"}
                if self.on_interrupted is not None:
                    try:
                        j["was"] = was
                        self.on_interrupted(j)
                    except Exception as e:   # never the start's end: said, and the record is interrupted all the same
                        self.api.log(f"{self.noun} {j['id']}: on_interrupted: {type(e).__name__}: {e}")
                    finally:
                        j.pop("was", None)
            (j.get("handles") or {}).pop("state", None)   # its cell lived in memory only
            if j.get("ended") and now - j["ended"] > self.keep:
                continue
            self.jobs[j["id"]] = j
        # Every journal left is a job that was running when grovyd stopped (one that ended removed its own), whether
        # or not its record survived: its partial outputs go.
        try:
            names = os.listdir(self.dir)
        except OSError:
            names = []
        for n in names:
            if n.endswith(".partial") and re.fullmatch(r"[0-9a-f]{1,32}", n[:-len(".partial")]):
                self._clean_partial(n[:-len(".partial")], self.jobs.get(n[:-len(".partial")]))
        self._save()

    def _journal_paths(self, jid):
        """The partial outputs a job's journal names: one JSON string per line (any byte of a name survives: a
        newline can't split one); a torn or stale line is skipped."""
        try:
            with open(self._journal(jid), "rb") as f:
                lines = f.read().split(b"\n")
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                p = json.loads(line)
            except ValueError:
                continue
            if isinstance(p, str) and p.startswith("/"):
                out.append(p)
        return out

    def _clean_partial(self, jid, j=None):
        paths = self._journal_paths(jid)
        try:
            if self.cleanup_fn is not None and j is not None:
                self.cleanup_fn(j, paths)
            else:
                for p in paths:
                    # only what this job could have made: a dot-name ending in its own suffix, a file or a link
                    base = os.path.basename(p)
                    if not (base.startswith(".") and base.endswith(self.suffix(jid))):
                        continue
                    try:
                        st = os.lstat(os.fsencode(p))
                        if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                            os.unlink(os.fsencode(p))
                    except FileNotFoundError:
                        pass
                    except OSError as e:
                        self.api.log(f"{self.noun} {jid}: couldn't remove partial {p!r}: {e}")
        finally:
            self._forget_files(jid)

    def _forget_files(self, jid):
        with self.lock:
            inf = self.inflight.pop(jid, None)
        if inf is not None:
            try:
                os.close(inf["fd"])
            except OSError:
                pass
        try:
            os.unlink(self._journal(jid))
        except OSError:
            pass

    def _save(self):
        with self.save_lock:
            with self.lock:
                data = [dict(j) for j in self.jobs.values()]
                self.saved, self.pending_save = time.monotonic(), False
            core.atomic_write_json(self.path, data)

    # ------------------------------------------------------------ who
    def _visible(self, call, j, me=False):
        if call.caller.is_user:
            return True
        if me is False:
            me = self.api.principal(call.caller)
        return me is not None and j.get("owner") == me

    def _find(self, call, jid):
        with self.lock:
            j = self.jobs.get(jid) if isinstance(jid, str) else None
        if j is None or not self._visible(call, j):
            raise CmdError("not_found", f"no {self.noun} {jid!r} (`{self.prefix.replace('.', ' ')} list` lists yours)")
        return j

    def resolve(self, value, call):
        """A domain type's resolve: the id of a job the caller may see, else not_found."""
        return self._find(call, value)["id"]

    def complete(self, prefix, call):
        with self.lock:
            js = list(self.jobs.values())
        me = None if call.caller.is_user else self.api.principal(call.caller)
        return sorted(j["id"] for j in js if j["id"].startswith(prefix or "") and self._visible(call, j, me))

    # ------------------------------------------------------------ views
    def view(self, j):
        h = j.get("handles") or {}
        out = {self.noun: j["id"], "state": j["state"], "who": j.get("who"), "created": j.get("created"),
               "started": j.get("started"), "ended": j.get("ended"), **(j.get("args") or {}),
               **(j.get("progress") or {}),
               "error": j.get("error"),
               "watch": {"cmd": f"{self.prefix}.get", "args": {self.noun: j["id"]}},
               "cancel": {"cmd": f"{self.prefix}.{self.cancel_verb}", "args": {self.noun: j["id"]}},
               "log": h.get("log"), "result": h.get("result")}
        return self.present(out, j) if self.present is not None else out

    def _tell(self, j, final=False):
        """Watchers hear: the read commands' keys, and the job's cell (rate-limited unless final)."""
        # One publish at a time per Jobs: the view is taken and set in the cell in the same order, so an older view
        # (a handler's progress) can never land after a newer one (stopped).
        with self.publish_lock:
            self._tell_locked(j, final)

    def _tell_locked(self, j, final):
        now = time.monotonic()
        with self.lock:
            if not final and now - self.published.get(j["id"], 0) < PUBLISH:
                # too soon: told at the end of the interval instead (never left untold: the last progress of a job
                # that then goes quiet, a server's last request, reaches its watchers)
                if j["id"] not in self.trailing:
                    self.trailing.add(j["id"])
                    t = threading.Timer(PUBLISH - (now - self.published.get(j["id"], 0)), self._trail, args=(j,))
                    t.daemon = True
                    t.start()
                return
            self.published[j["id"]] = now
            v = self.view(j)
            cell = (self.live.get(j["id"]) or {}).get("cell")
        try:
            if cell is not None:
                cell.set(v)
        except Exception:   # (removed or expired: the record is still told through the read commands)
            pass
        try:
            self.api.invalidate(self.prefix, f"{self.prefix}:{j['id']}")
        except RuntimeError:   # the plugin was unloaded meanwhile
            pass

    def _trail(self, j):
        with self.lock:
            self.trailing.discard(j["id"])
            if j["id"] not in self.jobs:
                return
        self._tell(j, final=True)

    # ------------------------------------------------------------ commands
    def new(self, call, args, progress=None, context=None, private=None, owned=()):
        owner = self.api.principal(call.caller)
        if owner is None:
            raise CmdError("unavailable", f"{self.prefix}.new: who you are can't be told for sure now (a session needs "
                                          "its stable id): try again in a moment")
        now = time.time()
        evicted = []
        with self.lock:
            self._expire(now)
            mine = [j for j in self.jobs.values() if j.get("owner") == owner]
            going = []   # a history: the oldest finished ones make room, once the call is sure to go ahead
            if self.kept is not None and len(mine) >= self.kept:
                done = sorted((j for j in mine if j["state"] in ENDED), key=lambda j: j.get("created") or 0)
                going = done[:len(mine) - self.kept + 1]
            held = self.reserved.get(owner, 0)   # (other new() calls of this owner, between this check and their record)
            if owner != "user":
                if len(mine) - len(going) + held >= OWNED_MAX:
                    raise CmdError("unavailable", f"you have {len(mine)} {self.noun}s kept: remove finished ones "
                                                  f"({self.prefix}.remove)")
                if sum(j["state"] not in ENDED for j in mine) + held >= ACTIVE_MAX:
                    raise CmdError("unavailable", f"you have {ACTIVE_MAX} {self.noun}s queued or running already")
            for j in going:
                evicted.append((j["id"], self._drop(j["id"])))
            self.reserved[owner] = held + 1
            jid = secrets.token_hex(6)
        for old, live in evicted:   # its handles may still be read (a slow reader): they expire, EVICTED_TTL later
            self._let_go(old, live, linger=EVICTED_TTL)
        made = []
        try:
            cell = self.api.cell(None, caller=call)
            made.append(cell)
            stream = self.api.stream(name=f"{self.noun}-{jid}.log", type="application/x-ndjson", caller=call)
            made.append(stream)
            promise = self.api.promise(caller=call)
            made.append(promise)
            c = call.caller
            who = ("you" if c.is_user else f"session {c.session}" if c.principal == "session"
                   else f"rule {c.rule}" if getattr(c, "rule", None) is not None else c.principal)
            j = {"id": jid, "kind": self.noun, "owner": owner, "who": who, "state": "queued", "created": now,
                 "started": None, "ended": None, "args": dict(args), "progress": dict(progress or {}), "error": None,
                 "handles": {"state": cell.handle, "log": stream.handle, "result": promise.handle}}
            with self.lock:
                self.jobs[jid] = j
                self.live[jid] = {"cell": cell, "stream": stream, "promise": promise, "log_ok": True, "logged": 0,
                                  "context": context, "private": private, "owned": list(owned)}
        except BaseException:
            for o in made:   # nothing half-made stays behind
                try:
                    o.remove()
                except Exception:
                    pass
            raise
        finally:
            with self.lock:
                n = self.reserved.get(owner, 1) - 1
                if n:
                    self.reserved[owner] = n
                else:
                    self.reserved.pop(owner, None)
        self._save()
        self._tell(j, final=True)
        self._pump()
        return {self.noun: jid, "state": cell.handle, "log": stream.handle, "result": promise.handle,
                "cancel": {"cmd": f"{self.prefix}.{self.cancel_verb}", "args": {self.noun: jid}},
                "watch": {"cmd": f"{self.prefix}.get", "args": {self.noun: jid}}}

    def get(self, call, jid):
        j = self._find(call, jid)
        with self.lock:
            return self.view(j)

    def list(self, call):
        with self.lock:
            js = sorted(self.jobs.values(), key=lambda j: j.get("created") or 0)
        me = None if call.caller.is_user else self.api.principal(call.caller)   # (once: it reads sessions.json)
        return [self.view(j) for j in js if self._visible(call, j, me)]

    def cancel(self, call, jid):
        j = self._find(call, jid)
        with self.lock:
            st = j["state"]
            if st in ENDED:
                raise CmdError("conflict", f"{self.noun} {jid} already {st}", {"state": st})
            self.cancelling.add(jid)
            queued = st == "queued"
            if queued:
                j["state"] = "running"   # (claimed here, so the pump can't start it: ended at once below)
        if queued:
            self._end(j, "cancelled", None)
        with self.lock:
            return self.view(j)

    def remove(self, call, jid):
        j = self._find(call, jid)
        with self.lock:
            if j["state"] not in ENDED:
                raise CmdError("conflict", f"{self.noun} {jid} is {j['state']}: {self.cancel_verb} it first", {"state": j["state"]})
            live = self._drop(jid)
        self._let_go(jid, live)
        return {self.noun: jid, "status": "removed"}

    def _drop(self, jid):
        """Under lock: forget a finished record. Returns what it held in memory (for _let_go, after the lock)."""
        self.jobs.pop(jid, None)
        self.published.pop(jid, None)
        return self.live.pop(jid, None) or {}

    def _let_go(self, jid, live, linger=None):
        # its handles go with it (made since grovyd started: else their TTL), and what new() was given to own;
        # linger: seconds they are kept at most instead (what can, .linger(): grovy's own objects)
        for o in [live.get(k) for k in ("cell", "stream", "promise")] + list(live.get("owned") or ()):
            if o is not None:
                try:
                    if linger is not None and hasattr(o, "linger"):
                        o.linger(linger)
                    else:
                        o.remove()
                except Exception:
                    pass
        self._forget_files(jid)
        self._save()
        try:
            self.api.invalidate(self.prefix, f"{self.prefix}:{jid}")
        except RuntimeError:
            pass

    def _expire(self, now):
        """Under lock: drop finished records older than keep."""
        for jid in [k for k, j in self.jobs.items() if j.get("ended") and now - j["ended"] > self.keep]:
            self.jobs.pop(jid)
            self.live.pop(jid, None)
            self._forget_files(jid)

    # ------------------------------------------------------------ running
    def _pump(self):
        start = []
        with self.lock:
            for j in sorted(self.jobs.values(), key=lambda x: x.get("created") or 0):
                if j["state"] != "queued" or j["id"] not in self.live:
                    continue
                owner = j.get("owner")
                free = self.user_free and owner == "user"
                if not free:
                    if self.running >= self.running_max:
                        continue   # (not break: one of yours further on may still start)
                    if self.running_owner is not None and self.owner_running.get(owner, 0) >= self.running_owner:
                        continue
                    self.running += 1
                    self.owner_running[owner] = self.owner_running.get(owner, 0) + 1
                    self.counted.add(j["id"])
                j["state"], j["started"] = "running", time.time()
                start.append(j)
        for j in start:
            self._save()
            self._tell(j, final=True)
            threading.Thread(target=self._work, args=(j,), name=f"grovy-{self.noun}-{j['id']}", daemon=True).start()

    def _work(self, j):
        state, error, data, result = "failed", None, None, None
        try:
            result = self.run(Ctx(self, j))
            state = "done"
        except Cancelled:
            state, error = "cancelled", {"code": "failed", "message": "cancelled"}
        except JobFailed as e:
            state, error, data = "failed", {"code": e.code, "message": e.message}, e.data
        except BaseException as e:   # a job must never take the daemon with it
            state, error = "failed", {"code": "failed", "message": f"{type(e).__name__}: {e}"}
            self.api.log(f"{self.noun} {j['id']}: {type(e).__name__}: {e}")
        with self.lock:
            if j["id"] in self.counted:
                self.counted.discard(j["id"])
                self.running -= 1
                owner = j.get("owner")
                n = self.owner_running.get(owner, 0) - 1
                if n > 0:
                    self.owner_running[owner] = n
                else:
                    self.owner_running.pop(owner, None)
            if self.api._dead:   # unloaded meanwhile (grovyd is going): as if it had stopped with it
                return
            if isinstance(data, dict):
                j["progress"] = dict(j.get("progress") or {}, **data)
        self._end(j, state, error, result)
        self._pump()

    def _end(self, j, state, error, result=None):
        with self.lock:
            j["state"], j["ended"], j["error"] = state, time.time(), error
            self.cancelling.discard(j["id"])
            live = self.live.get(j["id"]) or {}
            live.pop("context", None)   # (its live object: not needed past the job)
            live.pop("private", None)   # (the run is over: nothing of it is kept)
            view = self.view(j)
        self._forget_files(j["id"])   # (its partial outputs: dealt with by the job itself)
        self._save()
        self._tell(j, final=True)   # (watchers first: whoever waits on the promise finds the record final)
        s, p = live.get("stream"), live.get("promise")
        try:
            if s is not None:
                s.close(None if state == "done" else (error or {}).get("message") or state)
        except Exception:
            pass
        try:
            if p is not None:
                if state == "done":
                    p.resolve(dict(view, value=result) if result is not None else view)
                else:
                    p.reject((error or {}).get("code") or "failed", (error or {}).get("message") or state)
        except Exception:
            pass

    def _progress(self, j, fields, save=False):
        with self.lock:
            j["progress"] = dict(j.get("progress") or {}, **fields)
            save = save or time.monotonic() - self.saved >= SAVE_EVERY
        if save:
            self._save()
        self._tell(j)

    def _log(self, j, record):
        with self.lock:
            live = self.live.get(j["id"]) or {}
            s, ok = live.get("stream"), live.get("log_ok")
        if s is None or not ok:
            return
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace")
        try:
            if live.get("logged", 0) + len(line) > LOG_MAX:
                raise CmdError("unavailable", f"the log reached {LOG_MAX >> 20} MB: later records were dropped "
                                              "(the counts are whole)")
            s.write(line)
            live["logged"] = live.get("logged", 0) + len(line)
        except Exception as e:   # full (or removed): the record says so, the job carries on
            with self.lock:
                live["log_ok"] = False
                j["progress"] = dict(j.get("progress") or {}, log_full=str(getattr(e, "message", e))[:200])

    def _partial(self, j, paths, adding):
        """Journal the job's partial outputs now: one descriptor per job, one JSON string per line. A new one is
        appended (a batch of small files costs a line each, not the whole list again); removing rewrites it in
        place (pwrite, then truncate: never empty in between). Only names partial_name() gives are taken."""
        jid = j["id"]
        if adding:
            for path in paths:
                if not (os.path.isabs(path) and os.path.basename(path).startswith(".")
                        and os.path.basename(path).endswith(self.suffix(jid))):
                    raise ValueError(f"partial: {path!r} isn't named by ctx.partial_name()")
        with self.lock:
            inf = self.inflight.get(jid)
            if inf is None:
                if not adding:
                    return
                fd = os.open(self._journal(jid), os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
                inf = self.inflight[jid] = {"fd": fd, "paths": [], "size": 0}
            if adding:
                data = b"".join(json.dumps(p).encode() + b"\n" for p in paths)
                inf["paths"].extend(paths)
                os.pwrite(inf["fd"], data, inf["size"])
                inf["size"] += len(data)
                return
            gone = set(paths)
            left = [p for p in inf["paths"] if p not in gone]
            if len(left) == len(inf["paths"]):
                return
            inf["paths"] = left
            data = b"".join(json.dumps(p).encode() + b"\n" for p in left)
            os.pwrite(inf["fd"], data, 0)
            os.ftruncate(inf["fd"], len(data))
            inf["size"] = len(data)
