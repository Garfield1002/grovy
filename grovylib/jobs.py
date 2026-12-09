"""Jobs: work that outlives the call that started it (docs/commands.md §3, "A job is composed, not primitive").

A helper for plugins, built only from the plugin Api's objects (`grovy.jobs(noun, run)`, grovylib/plugins.py), not a
primitive: a job is a **record** (persisted in the plugin's data_dir), a **cell** with its state, a **stream** of log
records, a **promise** of its result and a **Callable** that cancels it:

    jobs = grovy.jobs("transfer", run, cleanup=None)
    jobs.new(call, args, progress={...})   -> {transfer: ID, state: its cell, log, result: its promise, cancel, watch}
    jobs.get(call, ID) / jobs.list(call) / jobs.cancel(call, ID) / jobs.remove(call, ID)

`run(ctx)` runs on a thread of the helper's own (never the caller's connection, never a plugin slot: a caller that
disconnects leaves it running), at most `running` jobs at once, the rest `queued`. ctx.args, ctx.id; ctx.progress(**f)
(merged into the record; watchers hear at most every PUBLISH s, and at once at the end); ctx.log(record) (one JSON
line on the log stream); ctx.cancelled() / ctx.check() (raises Cancelled once cancel was asked); ctx.partial(path)
(a path the job is about to create that is only a partial output until it says otherwise: removed if grovyd restarts
before the job ends). It returns the result (the job is `done`, the promise resolved with its final view), or raises
JobFailed(message, data) (`failed`, data merged into the record), Cancelled (`cancelled`); anything else is `failed`.

States: queued -> running -> done | failed | cancelled, or interrupted. **At most once**: a job queued or running when
grovyd stopped is `interrupted` at the next start, never resumed or re-run; the paths it gave ctx.partial() that still
exist are removed (cleanup(record, paths) instead, if given). Its pending promise is rejected and its open log stream
failed by grovy's own restart rules (objects.py); its cell is gone (the record has no `state` handle after that).

Who: a job is owned by its caller's stable principal (Api.principal: a session by its stable id, a rule by its
creator). Only the owner and you see, cancel or remove it; for anyone else it doesn't exist (not_found), as with rules.
Finished jobs are kept KEEP seconds, then dropped; an owner other than you may hold OWNED_MAX records (ACTIVE_MAX
queued or running).
"""
import json
import os
import secrets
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


class JobFailed(Exception):
    def __init__(self, message, data=None):
        super().__init__(message)
        self.message, self.data = str(message), data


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

    def cancelled(self):
        return self._job["id"] in self._jobs.cancelling

    def check(self):
        if self.cancelled():
            raise Cancelled()

    def progress(self, **fields):
        self._jobs._progress(self._job, fields)

    def log(self, record):
        self._jobs._log(self._job, record)

    def partial(self, path):
        self._jobs._partial(self._job, path)


class Jobs:
    def __init__(self, api, noun, run, cleanup=None, running=RUNNING, keep=KEEP):
        self.api, self.noun, self.run, self.cleanup_fn = api, noun, run, cleanup
        self.running_max, self.keep = running, keep
        self.dir = api.data_dir()
        self.path = os.path.join(self.dir, "jobs.json")
        self.lock = threading.Lock()
        self.save_lock = threading.Lock()
        self.jobs = {}          # id -> record (JSON)
        self.live = {}          # id -> {"cell", "stream", "promise"} for jobs of this run of grovyd
        self.cancelling = set()
        self.running = 0
        self.published = {}     # id -> monotonic of the last message to watchers
        self.saved = 0.0
        self.pending_save = False
        self._load()

    # ------------------------------------------------------------ persistence
    def _journal(self, jid):
        return os.path.join(self.dir, f"{jid}.partial")

    def _load(self):
        data = core.read_json(self.path, [])
        now = time.time()
        later = []
        for j in data if isinstance(data, list) else []:
            if not isinstance(j, dict) or not isinstance(j.get("id"), str) or j.get("state") not in STATES:
                continue
            if j["state"] not in ENDED:   # it was queued or running when grovyd stopped: at most once
                j["state"], j["ended"] = "interrupted", now
                j["error"] = {"code": "failed", "message": "interrupted: grovyd restarted before it finished"}
                later.append(j)
            j.get("handles", {}).pop("state", None)   # its cell lived in memory only
            if j.get("ended") and now - j["ended"] > self.keep:
                self._forget_files(j["id"])
                continue
            self.jobs[j["id"]] = j
        for j in later:
            self._clean_partial(j)
        self._save()

    def _clean_partial(self, j):
        paths = []
        try:
            with open(self._journal(j["id"])) as f:
                paths = [p for p in (line.rstrip("\n") for line in f) if p.startswith("/")]
        except OSError:
            pass
        try:
            if self.cleanup_fn is not None:
                self.cleanup_fn(j, paths)
            else:
                for p in paths:
                    try:
                        os.unlink(p)
                    except FileNotFoundError:
                        pass
                    except OSError as e:
                        self.api.log(f"{self.noun} {j['id']}: couldn't remove partial {p}: {e}")
        finally:
            self._forget_files(j["id"])

    def _forget_files(self, jid):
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
    def _visible(self, call, j):
        if call.caller.is_user:
            return True
        me = self.api.principal(call.caller)
        return me is not None and j.get("owner") == me

    def _find(self, call, jid):
        with self.lock:
            j = self.jobs.get(jid) if isinstance(jid, str) else None
        if j is None or not self._visible(call, j):
            raise CmdError("not_found", f"no {self.noun} {jid!r} (`{self.noun} list` lists yours)")
        return j

    def resolve(self, value, call):
        """A domain type's resolve: the id of a job the caller may see, else not_found."""
        return self._find(call, value)["id"]

    def complete(self, prefix, call):
        with self.lock:
            js = list(self.jobs.values())
        return sorted(j["id"] for j in js if j["id"].startswith(prefix or "") and self._visible(call, j))

    # ------------------------------------------------------------ views
    def view(self, j):
        h = j.get("handles") or {}
        out = {self.noun: j["id"], "state": j["state"], "who": j.get("who"), "created": j.get("created"),
               "started": j.get("started"), "ended": j.get("ended"), **(j.get("args") or {}),
               **(j.get("progress") or {}),
               "error": j.get("error"),
               "watch": {"cmd": f"{self.noun}.get", "args": {self.noun: j["id"]}},
               "cancel": {"cmd": f"{self.noun}.cancel", "args": {self.noun: j["id"]}},
               "log": h.get("log"), "result": h.get("result")}
        return out

    def _tell(self, j, final=False):
        """Watchers hear: the read commands' keys, and the job's cell (rate-limited unless final)."""
        now = time.monotonic()
        with self.lock:
            if not final and now - self.published.get(j["id"], 0) < PUBLISH:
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
            self.api.invalidate(self.noun, f"{self.noun}:{j['id']}")
        except RuntimeError:   # the plugin was unloaded meanwhile
            pass

    # ------------------------------------------------------------ commands
    def new(self, call, args, progress=None):
        owner = self.api.principal(call.caller)
        if owner is None:
            raise CmdError("unavailable", f"{self.noun}.new: who you are can't be told for sure now (a session needs "
                                          "its stable id): try again in a moment")
        now = time.time()
        with self.lock:
            self._expire(now)
            mine = [j for j in self.jobs.values() if j.get("owner") == owner]
            if owner != "user":
                if len(mine) >= OWNED_MAX:
                    raise CmdError("unavailable", f"you have {len(mine)} {self.noun}s kept: remove finished ones "
                                                  f"({self.noun}.remove)")
                if sum(j["state"] not in ENDED for j in mine) >= ACTIVE_MAX:
                    raise CmdError("unavailable", f"you have {ACTIVE_MAX} {self.noun}s queued or running already")
            jid = secrets.token_hex(6)
        cell = self.api.cell(None, caller=call)
        stream = self.api.stream(name=f"{self.noun}-{jid}.log", type="application/x-ndjson", caller=call)
        promise = self.api.promise(caller=call)
        c = call.caller
        who = ("you" if c.is_user else f"session {c.session}" if c.principal == "session"
               else f"rule {c.rule}" if getattr(c, "rule", None) is not None else c.principal)
        j = {"id": jid, "kind": self.noun, "owner": owner, "who": who, "state": "queued", "created": now,
             "started": None, "ended": None, "args": dict(args), "progress": dict(progress or {}), "error": None,
             "handles": {"state": cell.handle, "log": stream.handle, "result": promise.handle}}
        with self.lock:
            self.jobs[jid] = j
            self.live[jid] = {"cell": cell, "stream": stream, "promise": promise, "log_ok": True}
        self._save()
        self._tell(j, final=True)
        self._pump()
        return {self.noun: jid, "state": cell.handle, "log": stream.handle, "result": promise.handle,
                "cancel": {"cmd": f"{self.noun}.cancel", "args": {self.noun: jid}},
                "watch": {"cmd": f"{self.noun}.get", "args": {self.noun: jid}}}

    def get(self, call, jid):
        j = self._find(call, jid)
        with self.lock:
            return self.view(j)

    def list(self, call):
        with self.lock:
            js = sorted(self.jobs.values(), key=lambda j: j.get("created") or 0)
        return [self.view(j) for j in js if self._visible(call, j)]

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
                raise CmdError("conflict", f"{self.noun} {jid} is {j['state']}: cancel it first", {"state": j["state"]})
            self.jobs.pop(jid, None)
            live = self.live.pop(jid, None) or {}
            self.published.pop(jid, None)
        if live.get("cell") is not None:
            try:
                live["cell"].remove()
            except Exception:
                pass
        self._forget_files(jid)
        self._save()
        self.api.invalidate(self.noun, f"{self.noun}:{jid}")
        return {self.noun: jid, "status": "removed"}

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
                if self.running >= self.running_max:
                    break
                if j["state"] == "queued" and j["id"] in self.live:
                    j["state"], j["started"] = "running", time.time()
                    self.running += 1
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
            state, error, data = "failed", {"code": "failed", "message": e.message}, e.data
        except BaseException as e:   # a job must never take the daemon with it
            state, error = "failed", {"code": "failed", "message": f"{type(e).__name__}: {e}"}
            self.api.log(f"{self.noun} {j['id']}: {type(e).__name__}: {e}")
        with self.lock:
            self.running -= 1
            if isinstance(data, dict):
                j["progress"] = dict(j.get("progress") or {}, **data)
        self._end(j, state, error, result)
        self._pump()

    def _end(self, j, state, error, result=None):
        with self.lock:
            j["state"], j["ended"], j["error"] = state, time.time(), error
            self.cancelling.discard(j["id"])
            live = self.live.get(j["id"]) or {}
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
                    p.reject("failed", (error or {}).get("message") or state)
        except Exception:
            pass

    def _progress(self, j, fields):
        with self.lock:
            j["progress"] = dict(j.get("progress") or {}, **fields)
            save = time.monotonic() - self.saved >= SAVE_EVERY
        if save:
            self._save()
        self._tell(j)

    def _log(self, j, record):
        with self.lock:
            live = self.live.get(j["id"]) or {}
            s, ok = live.get("stream"), live.get("log_ok")
        if s is None or not ok:
            return
        try:
            s.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as e:   # full (or removed): the record says so, the job carries on
            with self.lock:
                live["log_ok"] = False
                j["progress"] = dict(j.get("progress") or {}, log_full=str(getattr(e, "message", e))[:200])

    def _partial(self, j, path):
        with open(self._journal(j["id"]), "a") as f:
            f.write(path + "\n")
