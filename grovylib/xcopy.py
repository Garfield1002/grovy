"""Copying between machines, composed by the caller (docs/DESIGN.md, "Copying between machines"). The REPL's `copy`
uses it; a script can too: `xcopy.copy("pc:/data/x", "/tmp/x")`.

One command runs on one machine, and a hub proxy of a peer's stream routes the call that names it to that peer
(peercmds.route), so no single command copies from one machine to another. This does it from the outside, on the
caller's own authority, with nothing but public commands:

    source machine:       files.list (the tree), stream.new {path} (each file's bytes, its writer kept to remove it)
    here:                 stream.get on that handle (through the hub's proxy for a peer's), chunk by chunk
    destination machine:  stream.new {open} + stream.send + stream.finish, while files.new {path, from} reads it there

files.new writes aside and renames in place, so a file is all there or not there: a stream that fails (an error
reading the source, Ctrl-C) fails files.new, which leaves nothing. Folders are made with files.new {dir}; links and
other special files are not copied (files.new makes files and folders only), and said. Content only: the mode is what
the destination's umask gives, the mtime is now.

It runs in this process: it stops with it (that is not a job; the daemon-side form waits for a routing decision,
docs/routing-proposal.md). The same machine on both ends is a real job: transfer.new there, followed.
"""
import base64
import os
import re
import threading

from . import cmdclient
from .cmdclient import CommandError

PLACE = re.compile(r"([a-z0-9][a-z0-9_-]{0,15}):(?=[/~])(.*)\Z", re.S)   # pc:/path or pc:~/path (peers.PEER_RE)
CHUNK = 1 << 20          # bytes read at a time (stream.get's own maximum)
SEND = 128 << 10         # bytes sent at a time: a forwarded call's body is at most 256 KB (grovyd.MAX_BODY), base64
TTL = 3600               # seconds the streams it makes last if it dies before removing them
NEW_TIMEOUT = 40.0       # seconds files.new may take there (a plugin command has 30 s)
SHOWN = 100              # failures and conflicts listed in a report (the counts are whole)
TERMINAL = ("done", "failed", "cancelled", "interrupted")


def place(text, default=None):
    """(machine or None for here, path) of `pc:/path`, `pc:~/x`, or a path on `default` (None: here)."""
    m = PLACE.match(text)
    return (m.group(1), m.group(2)) if m else (default, text)


def shown(machine, path):
    return f"{machine}:{path}" if machine else path


def _call(name, args, machine, timeout=30.0):
    return cmdclient.call(name, args, machine=machine, timeout=timeout)


def _quiet(name, args, machine):
    """A cleanup call: its failure changes nothing for the caller (the stream expires on its own)."""
    try:
        _call(name, args, machine, timeout=10.0)
    except (CommandError, OSError):
        pass


class Copy:
    """One copy: run() it. `report` says how far it got, whatever happens (Ctrl-C included)."""

    def __init__(self, src, dst, on_conflict="fail", on_progress=None, machine=None):
        if on_conflict not in ("fail", "skip", "replace"):
            raise CommandError("invalid", "on_conflict: fail, skip or replace")
        self.sm, self.sp = place(src, machine)
        self.dm, self.dp = place(dst, machine)
        self.mode, self.on_progress = on_conflict, on_progress
        self.report = {"from": shown(self.sm, self.sp), "to": shown(self.dm, self.dp), "on_conflict": on_conflict,
                       "state": "running", "bytes": 0, "total": 0,
                       "files": {"done": 0, "failed": 0, "skipped": 0, "total": 0}, "failures": [], "conflicted": []}

    # ---- reporting
    def progress(self):
        if self.on_progress is not None:
            self.on_progress(self.report)

    def failed(self, rel, why, n=1):
        self.report["files"]["failed"] += n
        if len(self.report["failures"]) < SHOWN:
            self.report["failures"].append({"path": rel or ".", "error": why})
        self.progress()

    def conflict_error(self, message):
        self.report["state"] = "failed"
        return CommandError("conflict", message, self.report)

    # ---- the plan
    def run(self):
        if (self.sm or "") == (self.dm or ""):
            return self.same_machine()
        try:
            return self.relay()
        except KeyboardInterrupt:
            self.report["state"] = "stopped"
            raise
        except CommandError:
            self.report["state"] = "failed"
            raise

    def same_machine(self):
        """Both ends on one machine: transfer.new there (a job: it goes on if this stops), followed until it ends."""
        got = _call("transfer.new", {"from": self.sp, "to": self.dp, "on_conflict": self.mode}, self.sm)
        self.report = dict(self.report, transfer=got["transfer"])
        it = cmdclient.watch("transfer.get", {"transfer": got["transfer"]}, machine=self.sm)
        try:
            for m in it:
                rec = m.get("result")
                if not isinstance(rec, dict):
                    continue
                self.report = dict(rec, transfer=got["transfer"], **({"machine": self.sm} if self.sm else {}))
                self.progress()
                if rec.get("state") in TERMINAL:
                    break
        finally:
            it.close()
        if self.report.get("state") != "done":
            err = self.report.get("error") or {}
            code = "conflict" if self.mode == "fail" and self.report.get("conflicted") else err.get("code") or "failed"
            raise CommandError(code, err.get("message") or f"the transfer {self.report.get('state')}", self.report)
        return self.report

    def listing(self, machine, folder):
        """{name: entry} of a folder there; None if it doesn't exist."""
        try:
            return {e["name"]: e for e in _call("files.list", {"path": folder}, machine)}
        except CommandError as e:
            if e.code == "not_found":
                return None
            raise

    def walk(self):
        """[(rel, entry)] of the source, folders before what they hold; the root's entry is rel ""."""
        try:
            top = _call("files.list", {"path": self.sp}, self.sm)
        except CommandError as e:
            if e.code != "invalid":   # (invalid: not a folder, so a file: read below)
                raise
            return [("", None)]
        out, todo = [("", {"type": "dir"})], [("", top)]
        while todo:
            rel, entries = todo.pop()
            for e in sorted(entries, key=lambda x: x["name"]):
                r = f"{rel}/{e['name']}" if rel else e["name"]
                out.append((r, e))
                if e["type"] == "dir":
                    todo.append((r, _call("files.list", {"path": e["path"]}, self.sm)))
        out.sort(key=lambda x: x[0].split("/"))
        return out

    def dest(self, rel):
        return self.dp.rstrip("/") + "/" + rel if rel else self.dp

    def relay(self):
        items = self.walk()
        is_dir = items[0][1] is not None
        parent, name = os.path.split(self.dp.rstrip("/"))
        there = self.listing(self.dm, parent or ".")
        if there is None:
            raise CommandError("not_found", f"{shown(self.dm, parent)}: no such folder (the copy goes in an existing "
                                            "folder)")
        root = there.get(name)
        if root is not None and (root["type"] == "dir") != is_dir:
            raise CommandError("conflict", f"{self.report['to']} is a {'folder' if root['type'] == 'dir' else 'file'} "
                                           "already (to is the copy's own path, not a folder to copy into)",
                               {"to": root["type"]})
        files = [(r, e) for r, e in items if e is None or e["type"] != "dir"]
        self.report["files"]["total"] = len(files)
        self.report["total"] = sum(e["size"] for _, e in files if e is not None and e["type"] == "file")
        if not is_dir:
            self.report["total"] = None   # (known once its stream is made)
        if self.mode == "fail":   # everything in the way is found first: then nothing is written
            self.precheck(items, root)
            if self.report["conflicted"]:
                n = len(self.report["conflicted"])
                raise self.conflict_error(f"{n} already at the destination (on_conflict fail: nothing written)")
        self.progress()
        skip = []   # folders that failed: nothing under them is tried
        for rel, e in items:
            if any(rel.startswith(s + "/") for s in skip):
                continue
            if e is None:
                self.file(self.sp, "")
            elif e["type"] == "dir":
                if not self.folder(rel, items):
                    skip.append(rel)
            elif e["type"] == "file":
                self.file(e["path"], rel)
            else:
                self.failed(rel, f"a {e['type']}: not copied (files.new makes files and folders only)")
        f = self.report["files"]
        if f["failed"]:
            self.report["state"] = "failed"
            raise CommandError("failed", f"{f['failed']} of {f['total']} failed (report: failures)", self.report)
        self.report["state"] = "done"
        self.progress()
        return self.report

    def precheck(self, items, root):
        """on_conflict fail: what is already where the copy goes (a file where a file goes, anything but a folder
        where a folder goes; nothing under a folder that isn't there yet is looked at)."""
        if items[0][1] is None or root is None:
            if root is not None:
                self.report["conflicted"].append(self.report["to"])
            return
        seen = {"": self.listing(self.dm, self.dp)}
        for rel, e in items[1:]:
            parent, name = rel.rpartition("/")[0], rel.rpartition("/")[2]
            inside = seen.get(parent)
            if inside is None:
                continue
            here = inside.get(name)
            if here is None:
                continue
            if e["type"] == "dir" and here["type"] == "dir":
                seen[rel] = self.listing(self.dm, self.dest(rel))
            elif len(self.report["conflicted"]) < SHOWN:
                self.report["conflicted"].append(shown(self.dm, self.dest(rel)))

    def folder(self, rel, items):
        if not rel:
            path = self.dp
        else:
            path = self.dest(rel)
        try:   # a folder already there is merged into
            _call("files.new", {"path": path, "dir": True, "if_absent": False}, self.dm)
            return True
        except CommandError as e:
            below = sum(1 for r, x in items if r.startswith(rel + "/") and x["type"] != "dir") if rel else \
                self.report["files"]["total"]
            if e.code == "conflict" and self.mode == "skip":
                self.report["files"]["skipped"] += below
                self.progress()
            else:
                self.failed(rel, f"{e.code}: {e.message}", max(below, 1))
            return False

    def file(self, src, rel):
        """One file: its bytes from the source machine into a stream on the destination's, which files.new reads
        there as they come."""
        dst = self.dest(rel)
        try:
            s = _call("stream.new", {"path": src, "ttl": TTL}, self.sm)
        except CommandError as e:
            if not rel:
                raise   # the only file: its error is the copy's
            return self.failed(rel, f"{e.code}: {e.message}")
        size = s.get("size", 0)
        if self.report["total"] is None:
            self.report["total"] = size
        try:
            w = _call("stream.new", {"open": True, "ttl": TTL, "name": os.path.basename(dst) or "file"}, self.dm)
        except CommandError:
            _quiet("stream.remove", {"writer": s["writer"]}, self.sm)
            raise
        out = {}

        def write():
            try:
                out["entry"] = _call("files.new", {"path": dst, "from": w["stream"]["$stream"],
                                                   "if_absent": self.mode != "replace"}, self.dm, NEW_TIMEOUT)
            except CommandError as e:
                out["error"] = e
            except Exception as e:   # (never a silent thread)
                out["error"] = CommandError("failed", f"{type(e).__name__}: {e}")
        t = threading.Thread(target=write, name="grovy-copy", daemon=True)
        t.start()
        sent, ok = 0, False
        try:
            while not out:   # files.new answering early (a conflict) stops the reading
                got = _call("stream.get", {"stream": s["stream"]["$stream"], "from": sent, "max": CHUNK}, self.sm)
                data = base64.b64decode(got["data"])
                for i in range(0, len(data), SEND):
                    part = data[i:i + SEND]
                    _call("stream.send", {"writer": w["writer"], "at": sent,
                                          "data": base64.b64encode(part).decode()}, self.dm)
                    sent += len(part)
                    self.report["bytes"] += len(part)
                    self.progress()
                if got.get("state") == "failed":
                    err = got.get("error") if isinstance(got.get("error"), dict) else {}
                    raise CommandError("failed", f"reading it: {err.get('message') or 'the stream failed'}")
                if got.get("eof") or (not data and got["next"] >= got["size"]):
                    break
            _call("stream.finish", {"writer": w["writer"]}, self.dm)
            ok = True
        except BaseException as e:   # a read failing, Ctrl-C: files.new fails, so nothing is placed
            why = "stopped" if isinstance(e, KeyboardInterrupt) else f"{getattr(e, 'code', 'failed')}: " \
                                                                     f"{getattr(e, 'message', e)}"
            _quiet("stream.finish", {"writer": w["writer"], "error": why[:2000]}, self.dm)
            t.join(NEW_TIMEOUT)
            self.report["bytes"] -= sent
            if not isinstance(e, CommandError) or not rel:
                raise
            return self.failed(rel, why)
        finally:
            if ok:
                t.join(NEW_TIMEOUT + 5)
            _quiet("stream.remove", {"writer": w["writer"]}, self.dm)
            _quiet("stream.remove", {"writer": s["writer"]}, self.sm)
        if t.is_alive():
            self.report["bytes"] -= sent
            return self.failed(rel, f"no answer from files.new on {self.dm or 'this machine'} (it may still finish)")
        e = out.get("error")
        if e is None:
            self.report["files"]["done"] += 1
            self.progress()
            return
        self.report["bytes"] -= sent
        if e.code == "conflict" and self.mode == "skip":
            self.report["files"]["skipped"] += 1
            self.progress()
            return
        if e.code == "conflict" and self.mode == "fail":   # (checked first: so it came meanwhile)
            self.report["conflicted"].append(shown(self.dm, dst))
            raise self.conflict_error(f"{shown(self.dm, dst)} appeared at the destination while copying "
                                      "(on_conflict fail)")
        if not rel:
            raise e
        self.failed(rel, f"{e.code}: {e.message}")


def copy(src, dst, on_conflict="fail", on_progress=None, machine=None):
    """Copy `src` to `dst` (each a path here, or `pc:/path` on a peer; `machine`: where a bare path is), a file or a
    folder and everything in it; `dst` is the copy's own path (a folder there is merged into). on_conflict: fail
    (checked first: nothing written), skip, or replace (files only). Returns the report; raises CommandError (its
    data the report) for a failure, partial or whole. Same machine: transfer.new there, followed to its end."""
    return Copy(src, dst, on_conflict, on_progress, machine).run()
