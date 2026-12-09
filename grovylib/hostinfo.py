"""What this computer's OS says about it: the one place grovy reads host-specific sources (Linux's /proc today).

`read()` returns raw measurements; grovylib/machinecmds.py turns them into `machine.get`'s Known values (quantised,
CPU share from two readings). Anything this system can't tell is None, with why in `unknown`: never a guess, so on a
system without /proc (macOS) the fields read from /proc are unknown, and the portable ones (load, cores) still come.
Another OS gets its own branch here; nothing outside this module knows where the numbers come from.

Which disks: filesystems on a block device (`/dev/...`) or ZFS, one entry per device (its shortest mount point), not
read-only images (squashfs, iso9660): so no tmpfs, proc, overlay, bind mounts twice, snaps' loop images. Network
filesystems are left out on purpose: asking a hung NFS server for its free space blocks, and a sampler must not.
"""
import os

STAT, MEMINFO, UPTIME, MOUNTS = "/proc/stat", "/proc/meminfo", "/proc/uptime", "/proc/self/mounts"
IMAGES = frozenset({"squashfs", "iso9660", "udf", "erofs"})   # read-only images: their free space is always 0
NOT_HERE = "this system doesn't say (no /proc)"


def _text(path):
    with open(path, encoding="ascii", errors="replace") as f:
        return f.read(1 << 20)


def _unescape(s):
    """A /proc/mounts field: spaces and the like are octal escapes (\\040)."""
    out, i = [], 0
    while i < len(s):
        if s[i] == "\\" and len(s[i + 1:i + 4]) == 3 and s[i + 1:i + 4].isdigit():
            out.append(chr(int(s[i + 1:i + 4], 8)))
            i += 4
        else:
            out.append(s[i])
            i += 1
    return "".join(out)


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
    """[(mount, total bytes or None, free bytes or None)], or None when this system doesn't list its mounts."""
    try:
        lines = _text(MOUNTS).splitlines()
    except OSError:
        return None
    best = {}   # device -> mount (the shortest)
    for line in lines:
        f = line.split()
        if len(f) < 3:
            continue
        src, mount, fstype = _unescape(f[0]), _unescape(f[1]), f[2]
        if fstype in IMAGES or not (src.startswith("/dev/") or fstype == "zfs"):
            continue
        if src not in best or len(mount) < len(best[src]):
            best[src] = mount
    out = []
    for mount in sorted(set(best.values())):
        try:
            s = os.statvfs(mount)
            out.append((mount, s.f_blocks * s.f_frsize, s.f_bavail * s.f_frsize))
        except OSError:
            out.append((mount, None, None))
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
