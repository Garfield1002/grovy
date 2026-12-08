"""A stream of JSON records, offset-addressed and persistent (docs/commands.md §3, Stream: "occurrences that are
history are a stream of JSON records"). Notifications (needs you / finished / failed) are the first: Store._notify
appends one per notification, `notification.list {from}` reads from an offset, a watch on it says "more came", and
a rule over it (grovylib/rules.py) runs once per record, in order, keeping its offset across restarts.

The offset of a record is its number `n` (1, 2, ...; never reused, kept across restarts). The last KEEP records
are kept (memory and `$STATE/NAME.jsonl`); reading before them is `gone` with `data.earliest`, never a silent gap.
"""
import json
import os
import threading

from . import core

KEEP = 2000          # records kept; older ones are dropped whole (reading them: gone)
READ_MAX = 500       # records in one read


class RecordLog:
    def __init__(self, path, keep=KEEP, on_append=None):
        self.path, self.keep, self.on_append = path, keep, on_append
        self.lock = threading.Lock()   # only in-memory work and one short append under it
        self.items = []     # [(record, cause)]
        self.next = 1
        self.lines = 0      # lines in the file (it is rewritten to the kept ones when it grows past 2 x keep)
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    self.lines += 1
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and isinstance(r.get("n"), int) and r["n"] >= self.next:
                        self.items.append((r, None))
                        self.next = r["n"] + 1
        except OSError:
            pass
        self.items = self.items[-self.keep:]

    @property
    def earliest(self):
        with self.lock:
            return self.items[0][0]["n"] if self.items else self.next

    def append(self, rec, cause=None):
        """Add one record (a dict; `n` and `ts` are filled in). Returns its n. Never raises for disk trouble (the
        record stays in memory; said once on stderr)."""
        with self.lock:
            r = dict(rec, n=self.next, ts=core.now())
            self.next += 1
            self.items.append((r, cause))
            if len(self.items) > self.keep:
                del self.items[:len(self.items) - self.keep]
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                self.lines += 1
                if self.lines > 2 * self.keep:   # rewritten to what is kept (atomically)
                    self._rewrite()
                    self.lines = len(self.items)
            except OSError as e:
                if not getattr(self, "_warned", False):
                    print(f"grovyd: can't write {self.path}: {e}", flush=True)
                    self._warned = True
        if self.on_append:
            self.on_append()
        return r["n"]

    def _rewrite(self):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for x, _ in self.items:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
        os.replace(tmp, self.path)

    def read(self, start=None, limit=READ_MAX, with_cause=False):
        """{"records", "next", "earliest"}: the records numbered `start` and after (None: the last `limit`).
        Raises LookupError(earliest) when `start` is before what is kept."""
        limit = max(1, min(int(limit), READ_MAX))
        with self.lock:
            first = self.items[0][0]["n"] if self.items else self.next
            if start is None:
                got = self.items[-limit:]
            else:
                if start < first and self.items:
                    raise LookupError(first)
                i = max(0, start - first)
                got = self.items[i:i + limit]
            nxt = got[-1][0]["n"] + 1 if got else self.next if start is None else min(max(start, first), self.next)
            recs = [(dict(r), c) for r, c in got] if with_cause else [dict(r) for r, _ in got]
            return {"records": recs, "next": nxt, "earliest": first}
