"""What this computer's OS says about it: the one place grovy reads host-specific sources (Linux's /proc today).

`read()` returns raw measurements; grovylib/machinecmds.py turns them into `machine.get`'s Known values (quantised,
CPU share from two readings). Anything this system can't tell is None, with why in `unknown`: never a guess, so on a
system without /proc (macOS) the fields read from /proc are unknown, and the portable ones (load, cores) still come.
Another OS gets its own branch here; nothing outside this module knows where the numbers come from.

Which disks: filesystems on a block device (`/dev/...`) or ZFS, one entry per device (its shortest mount point), not
read-only images (squashfs, iso9660): so no tmpfs, proc, overlay, bind mounts twice, snaps' loop images. Network
filesystems are left out on purpose (a hung NFS server never answers); a local disk that doesn't say its size within
STATVFS_TIMEOUT is unknown ("not answering"), and asked again only once that call returns.
"""
import os
import threading
import time

STAT, MEMINFO, UPTIME, MOUNTS = "/proc/stat", "/proc/meminfo", "/proc/uptime", "/proc/self/mounts"
IMAGES = frozenset({"squashfs", "iso9660", "udf", "erofs"})   # read-only images: their free space is always 0
NOT_HERE = "this system doesn't say (no /proc)"


def _text(path):
    with open(path, encoding="ascii", errors="replace") as f:
        return f.read(1 << 20)


def _unescape(b):
    """A /proc/mounts field (bytes): spaces and the like are octal escapes (\\040). Bytes stay bytes: a mount
    point is whatever the filesystem says, UTF-8 or not."""
    out, i = bytearray(), 0
    while i < len(b):
        esc = b[i + 1:i + 4]
        if b[i] == 0x5c and len(esc) == 3 and esc.isdigit():
            out.append(int(esc, 8) & 0xff)
            i += 4
        else:
            out.append(b[i])
            i += 1
    return bytes(out)


STATVFS_TIMEOUT = 1.0   # seconds a disk has to say its size (a suspended pool or a dying USB disk never does)
_stuck, _stuck_lock = set(), threading.Lock()   # mounts whose statvfs hasn't returned yet: not asked again meanwhile


def _sizes(mounts, timeout=None):
    """{mount: (total, free) | why} for each mount (bytes), each asked on its own thread; one that doesn't answer
    within the timeout is "not answering" (and isn't asked again until its call returns)."""
    timeout = STATVFS_TIMEOUT if timeout is None else timeout
    got, threads = {}, []

    def ask(m):
        try:
            s = os.statvfs(m)
            got[m] = (s.f_blocks * s.f_frsize, s.f_bavail * s.f_frsize)
        except OSError as e:
            got[m] = f"couldn't read its size ({e.strerror or type(e).__name__})"
        finally:
            with _stuck_lock:
                _stuck.discard(m)
    for m in mounts:
        with _stuck_lock:
            if m in _stuck:
                got[m] = "not answering"
                continue
            _stuck.add(m)
        t = threading.Thread(target=ask, args=(m,), name="grovy-statvfs", daemon=True)
        t.start()
        threads.append((m, t))
    end = time.monotonic() + timeout
    for m, t in threads:
        t.join(max(0.0, end - time.monotonic()))
    return {m: got.get(m, "not answering") for m in mounts}


def cpu_times():
    """(busy, total) jiffies over all CPUs since boot, or None."""
    try:
        first = _text(STAT).split("\n", 1)[0].split()
    except OSError:
        return None
    if not first or first[0] != "cpu" or len(first) < 5:
        return None
    try:
        n = [int(x) for x in first[1:9]]   # user nice system idle iowait irq softirq steal (guest is inside user)
    except ValueError:
        return None
    total = sum(n)
    idle = n[3] + (n[4] if len(n) > 4 else 0)
    return total - idle, total


def memory():
    """(total, available) bytes, or None."""
    try:
        lines = _text(MEMINFO).splitlines()
    except OSError:
        return None
    got = {}
    for line in lines:
        k, _, v = line.partition(":")
        parts = v.split()
        if k in ("MemTotal", "MemAvailable") and parts and parts[0].isdigit():
            got[k] = int(parts[0]) * 1024
    if len(got) != 2:
        return None
    return got["MemTotal"], got["MemAvailable"]


def uptime():
    try:
        return float(_text(UPTIME).split()[0])
    except (OSError, IndexError, ValueError):
        return None


def disks():
    """[(mount, total bytes or None, free bytes or None, why or None)], or None when this system doesn't list its
    mounts. A mount point that isn't UTF-8 is shown with U+FFFD where its bytes don't decode (asked by its bytes)."""
    try:
        with open(MOUNTS, "rb") as f:
            lines = f.read(4 << 20).split(b"\n")
    except OSError:
        return None
    best = {}   # device -> mount (the shortest)
    for line in lines:
        f = line.split()
        if len(f) < 3:
            continue
        src, mount, fstype = _unescape(f[0]), _unescape(f[1]), f[2].decode("ascii", "replace")
        if fstype in IMAGES or not (src.startswith(b"/dev/") or fstype == "zfs"):
            continue
        if src not in best or len(mount) < len(best[src]):
            best[src] = mount
    mounts = sorted(set(best.values()))
    sizes = _sizes(mounts)
    out = []
    for m in mounts:
        v = sizes[m]
        name = m.decode("utf-8", "replace")
        out.append((name, *v, None) if isinstance(v, tuple) else (name, None, None, v))
    return out


def read():
    """Everything at once: {cpu: (busy, total)|None, cores, load: (1, 5, 15)|None, memory: (total, available)|None,
    disks: [(mount, total, free)]|None, uptime: seconds|None, unknown: {field: why}}."""
    why = {}
    try:
        load = os.getloadavg()
    except (OSError, AttributeError):
        load = None
        why["load"] = "this system doesn't say"
    got = {"cpu": cpu_times(), "cores": os.cpu_count(), "load": load, "memory": memory(), "disks": disks(),
           "uptime": uptime()}
    for k in ("cpu", "memory", "disks", "uptime"):
        if got[k] is None:
            why[k] = NOT_HERE if not os.path.exists("/proc") else "couldn't read it from /proc"
    if got["cores"] is None:
        why["cores"] = "this system doesn't say"
    got["unknown"] = why
    return got
