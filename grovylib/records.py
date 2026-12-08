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
import time

from . import core

KEEP = 2000          # records kept; older ones are dropped whole (reading them: gone)
READ_MAX = 500       # records in one read


class RecordLog:
    def __init__(self, path, keep=KEEP, on_append=None):
        self.path, self.keep, self.on_append = path, keep, on_append
        self.lock = threading.Lock()   # only in-memory work under it
        self.wrote = threading.Condition(self.lock)
        self.pending, self.busy, self.writer, self._warned, self.closed = [], False, None, False, False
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
        """Add one record (a dict; `n` and `ts` are filled in). Returns its n. In memory at once; written to the
        file by a writer thread (no file I/O here: Store._notify calls this under Store.lock). Never raises for disk
        trouble (the record stays in memory; said once on stderr)."""
        with self.lock:
            r = dict(rec, n=self.next, ts=core.now())
            self.next += 1
            self.items.append((r, cause))
            if len(self.items) > self.keep:
                del self.items[:len(self.items) - self.keep]
            if self.closed:
                return r["n"]
            self.pending.append(r)
            self.wrote.notify_all()
            if self.writer is None or not self.writer.is_alive():
                self.writer = threading.Thread(target=self._write_loop, daemon=True, name="grovy-records")
                self.writer.start()
        if self.on_append:
            self.on_append()
        return r["n"]

    def _write_loop(self):
        while True:
            with self.lock:
                while not self.pending:
                    self.busy = False
                    self.wrote.notify_all()
                    if not self.wrote.wait(30):
                        if not self.pending:
                            self.writer = None
                            return
                if self.closed:
                    self.pending, self.busy, self.writer = [], False, None
                    self.wrote.notify_all()
                    return
                batch, self.pending, self.busy = self.pending, [], True
                snapshot = [x for x, _ in self.items] if self.lines + len(batch) > 2 * self.keep else None
            try:
                if snapshot is not None:   # rewritten to what is kept (atomically): it holds the batch too
                    self._rewrite(snapshot)
                    n = len(snapshot)
                else:
                    fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    with os.fdopen(fd, "a", encoding="utf-8") as f:
                        f.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in batch))
                    n = None
                with self.lock:
                    self.lines = n if n is not None else self.lines + len(batch)
            except OSError as e:
                if not self._warned:
                    print(f"grovyd: can't write {self.path}: {e}", flush=True)
                    self._warned = True

    def reserve(self, n):
        """Never number a record below `n` again: a reader persisted that it has read up to there (a rule's offset,
        synced with its intent) while the records themselves may not have reached the file before a crash."""
        with self.lock:
            if isinstance(n, int) and n > self.next:
                self.next = n

    def close(self):
        """No more writes (its file is about to be removed): what is pending is dropped."""
        with self.lock:
            self.closed = True
            self.pending = []
            self.wrote.notify_all()
        self.flush()

    def flush(self, timeout=5.0):
        """Wait until what was appended is on disk (tests; grovyd stopping)."""
        end = time.monotonic() + timeout
        with self.lock:
            while (self.pending or self.busy) and time.monotonic() < end:
                self.wrote.wait(0.05)

    def _rewrite(self, records):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for x in records:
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
