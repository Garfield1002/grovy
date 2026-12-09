"""grovy's built-in archive plugin: make, list and extract archives on the machine it runs on (docs/DESIGN.md,
"Archives"). Through the plugin Api only, like any plugin; another machine's are its own grovyd's (`--machine pc`).

Commands:
    archive.new {path, from: [paths], format?, if_absent=true}   make an archive of files and folders, as a job
        (tar, tar.gz, tar.bz2, tar.xz, zip; gz, bz2, xz of one file). The format is the path's extension unless given.
    archive.list {path, where?, limit?, after?}   an archive's entries, a page at a time ({format, items, next}):
        name, type, size, mtime, mode, target, and `refused` (why extracting would refuse it, else null)
    archive.open {path, to, on_conflict: fail|skip|replace, max_bytes?, max_entries?}   extract into folder `to`,
        as a job
    archive.job.get / .list / .cancel / .remove   the jobs (grovylib/jobs.py: state watch, log stream, result promise)

The format is read from the file's first bytes, never from its name: zip, gzip, bzip2, xz, and inside a compressed
stream a tar (else the stream is one compressed file, extracted as one file named after the archive, its last
extension dropped).

Extraction is safe for any archive, whoever made it (tarfile's "data" filter, stricter):
* An entry's name is refused (the entry is skipped, logged, counted failed; the rest go on) if it is absolute, has a
  `..` component, a NUL, more than DEPTH_MAX parts or NAME_BYTES bytes. Devices, fifos and other kinds are refused.
* A symlink is refused if its target is absolute or, resolved inside the extracted tree once everything is out
  (links to links included), leads outside it. A hard link must name a regular file extracted before it: its bytes
  are copied (never linked to anything outside). Nothing is ever written through a link: every folder is opened from
  the staging folder one component at a time with O_NOFOLLOW, so a link (or file) in the way fails that entry.
  (Links are judged inside the staging folder: one merged into a `to` that already holds a link can lead outside
  through that link, never written through.)
* Modes: setuid, setgid, sticky and group/other write bits dropped; a file is always readable and writable by you,
  executable by others only if by you. Owners are never set. A folder gets the umask's default.
* Bombs: at most max_entries entries, and as many files, folders and links made (a folder a deeper name needs
  counts too), at most max_bytes bytes (default ENTRIES_DEFAULT, BYTES_DEFAULT; each thing made also counts NODE_BYTES),
  at most HEADER_MAX bytes of headers between two entries (pax and GNU long-name headers are read into memory), a
  zip's central directory at most CD_MAX bytes and its records counted (never its end record's word for it) before
  zipfile reads it, and it stops when the disk would keep less than MIN_FREE bytes or MIN_INODES inodes free
  (checked every FREE_EVERY bytes or FREE_NODES things made). Each is the job failing, with nothing placed.
* Everything is first extracted into a staging folder of the job's (`.NAME~N.grovy-ID.part`: in `to`'s parent when
  `to` doesn't exist, else inside `to`), files fsynced, then placed: renamed into place whole (a new `to`), or merged
  entry by entry (`to` exists: fail checks every conflict first and places nothing if any; skip; replace files,
  never folders). An archive that is damaged, cancelled, over a cap, or a grovyd restart while extracting: the
  staging folder is removed and nothing is placed. Placing isn't cancelled (renames, quick): a cancel that comes
  then is too late, and the job ends as placing does. Something that appears in `to` between fail's check and its
  placing is left as it is (a conflict: the job ends `conflict`), the rest placed.

archive.new walks its sources like transfer.new (folder descriptors, no link followed: links are stored as links;
other kinds are failed entries), writes the archive to a partial name beside `path`, fsyncs it and places it (never
over something that appeared, with if_absent). A file that changes while it is read is stored as read (padded with
zeros if it shrank: a tar header says its size first) and listed: the job then ends failed, the archive placed.
"""
import errno
import os
import stat
import time

CHUNK = 1 << 20              # bytes read and written at a time (cancel and progress are checked between chunks)
BYTES_DEFAULT = 8 << 30      # bytes an extraction writes at most, unless max_bytes says otherwise
BYTES_MAX = 1 << 40
ENTRIES_DEFAULT = 200_000    # entries an archive may have, unless max_entries says otherwise
ENTRIES_MAX = 10_000_000
HEADER_MAX = 1 << 20         # bytes of tar headers between two entries (pax / long names): more is refused
CD_MAX = 16 << 20            # bytes of a zip's central directory (read into memory, ~10x that while parsed)
MIN_FREE = 1 << 30           # an extraction stops when its disk would have less than this free
MIN_INODES = 10_000          # ... or fewer inodes than this free (file systems that count them)
FREE_EVERY = 64 << 20        # bytes written between two free-space checks
FREE_NODES = 4096            # files, folders and links made between two free-space checks
NODE_BYTES = 4096            # what each file, folder and link made counts toward max_bytes, besides its bytes
DEPTH_MAX = 128              # parts of an entry's name
NAME_BYTES = 4096            # bytes of an entry's name
LINK_BYTES = 4095            # bytes of a symlink's target
LINK_HOPS = 40               # links followed resolving one (Linux's own limit): a longer chain is refused
LIST_LIMIT = 1000            # entries a listing page holds by default
LIST_MAX = 10_000
LIST_ZIP = ENTRIES_DEFAULT   # entries a zip may have for archive.list (each page parses its whole directory)
SNIFF = 20 * 1024            # decompressed bytes read to tell a compressed tar from one compressed file
INFLIGHT = 64                # files written and waiting for their fsync at once
SHOWN = 100                  # failures and conflicts listed in the record
pace = None                  # tests: called with the job's ctx after each chunk (a throttle)

TAR_COMP = {"tar": None, "tar.gz": "gz", "tar.bz2": "bz2", "tar.xz": "xz"}
SINGLE = {"gz": "gz", "bz2": "bz2", "xz": "xz"}
FORMATS = list(TAR_COMP) + ["zip"] + list(SINGLE)
EXTENSIONS = [(".tar.gz", "tar.gz"), (".tgz", "tar.gz"), (".tar.bz2", "tar.bz2"), (".tbz2", "tar.bz2"),
              (".tbz", "tar.bz2"), (".tar.xz", "tar.xz"), (".txz", "tar.xz"), (".tar", "tar"), (".zip", "zip"),
              (".gz", "gz"), (".bz2", "bz2"), (".xz", "xz")]

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
OWN = "grovy's own folder (a bind mount of its settings or state?): not read or written"


def unknown(reason):
    return {"$unknown": {"reason": reason}}


class Refused(Exception):
    """One entry isn't extracted (or archived): why. The rest go on."""


class Fatal(Exception):
    """The whole archive is refused or unreadable (damaged, a cap passed): nothing is placed."""


def shown(p):
    """A name for JSON: bytes that aren't UTF-8 (surrogateescape) shown as \\xNN."""
    return p.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def os_error(grovy, path, e):
    why = f"{path}: {e.strerror or e}"
    if e.errno == errno.ENOENT:
        return grovy.Error("not_found", why)
    return grovy.Error("failed", why, {"errno": errno.errorcode.get(e.errno, str(e.errno))})


def open_dir(path):
    """A folder's descriptor, walked from / one component at a time without following a link (path is canonical:
    a link swapped in since the grants saw it is refused, ELOOP/ENOTDIR)."""
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in [p for p in path.split("/") if p]:
            nfd = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def lstat_at(dfd, name):
    try:
        return os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _umask():
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8)
    except (OSError, ValueError, IndexError):
        pass
    return 0o077


_renameat2 = []


def rename_noreplace(sfd, src, dfd, dst):
    """Rename never replacing what is there (FileExistsError): renameat2(RENAME_NOREPLACE) on Linux; elsewhere a
    check then a rename (rename never replaces a non-empty folder; the gap can only lose an empty one or a file
    made in it)."""
    if not _renameat2:
        try:
            import ctypes
            f = ctypes.CDLL(None, use_errno=True).renameat2
            f.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            f.restype = ctypes.c_int
            _renameat2.append(f)
        except (OSError, AttributeError, ImportError):
            _renameat2.append(None)
    f = _renameat2[0]
    if f is not None:
        import ctypes
        if f(sfd, os.fsencode(src), dfd, os.fsencode(dst), 1) == 0:
            return
        e = ctypes.get_errno()
        if e not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)):
            raise OSError(e, os.strerror(e), dst)
    if lstat_at(dfd, dst) is not None:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
    os.rename(src, dst, src_dir_fd=sfd, dst_dir_fd=dfd)


def open_file(path):
    """An archive to read: a regular file (opened without following a link, without blocking on a fifo)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Fatal(f"{shown(path)}: not a regular file")
        os.set_blocking(fd, True)
        return os.fdopen(fd, "rb"), st
    except BaseException:
        os.close(fd)
        raise


# ------------------------------------------------------------------------------------------------ formats
def _decompress(comp, raw):
    if comp == "gz":
        import gzip
        return gzip.GzipFile(fileobj=raw, mode="rb")
    if comp == "bz2":
        import bz2
        return bz2.BZ2File(raw, "rb")
    import lzma
    return lzma.LZMAFile(raw, "rb")


def _tar_header(buf):
    """Whether 512 bytes are a valid tar header (its checksum right)."""
    import tarfile
    if len(buf) < 512:
        return False
    try:
        tarfile.TarInfo.frombuf(buf[:512], "utf-8", "surrogateescape")
        return True
    except tarfile.HeaderError:
        return False


DAMAGED = None   # (filled by _damaged_types)


def _damaged_types():
    """The exceptions a damaged archive raises while read (each module's own), plus OSError and EOFError."""
    global DAMAGED
    if DAMAGED is None:
        import tarfile
        import zipfile
        import zlib
        out = [tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError]
        try:
            import lzma
            out.append(lzma.LZMAError)
        except ImportError:
            pass
        DAMAGED = tuple(out)
    return DAMAGED


def sniff(raw):
    """(kind, comp) from a file's first bytes: ("tar", None|gz|bz2|xz), ("zip", None) or ("single", gz|bz2|xz).
    Raises Fatal for anything else."""
    raw.seek(0)
    head = raw.read(512)
    raw.seek(0)
    comp = ("gz" if head[:2] == b"\x1f\x8b" else "bz2" if head[:3] == b"BZh" else
            "xz" if head[:6] == b"\xfd7zXZ\x00" else None)
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip", None
    if comp is None:
        if head[257:262] == b"ustar" or _tar_header(head):
            return "tar", None
        if len(head) == 0:
            raise Fatal("an empty file, not an archive")
        if head == b"\0" * len(head) and len(head) % 512 == 0:
            return "tar", None   # (an empty tar: only its end blocks)
        import zipfile
        try:
            if zipfile.is_zipfile(raw):   # (a zip with something before it: a self-extracting one)
                return "zip", None
        finally:
            raw.seek(0)
        raise Fatal("not an archive grovy reads (tar, tar.gz, tar.bz2, tar.xz, zip; gz, bz2, xz of one file)")
    try:
        d = _decompress(comp, raw)
        buf = b""
        while len(buf) < SNIFF:
            b = d.read(SNIFF - len(buf))
            if not b:
                break
            buf += b
        eof = len(buf) < SNIFF
    except _damaged_types() as e:
        raise Fatal(f"damaged {comp} data: {e}")
    finally:
        raw.seek(0)
    if buf[257:262] == b"ustar" or _tar_header(buf):
        return "tar", comp
    if buf and eof and buf == b"\0" * len(buf) and len(buf) % 512 == 0:
        return "tar", comp   # an empty tar, compressed
    return "single", comp


def format_of(path):
    low = path.lower()
    for ext, fmt in EXTENSIONS:
        if low.endswith(ext) and len(low) > len(ext):
            return fmt
    return None


# ------------------------------------------------------------------------------------------------ entries
class Entry:
    __slots__ = ("name", "type", "size", "mtime", "mode", "target", "why", "parts", "reader", "link_parts")

    def __init__(self, name, type_, size, mtime, mode, target=None, reader=None):
        self.name, self.type, self.size, self.mtime, self.mode = name, type_, size, mtime, mode
        self.target, self.reader, self.why, self.parts, self.link_parts = target, reader, None, None, None

    def view(self):
        return {"name": shown(self.name), "type": self.type, "size": self.size,
                "mtime": self.mtime, "mode": format(self.mode, "04o") if self.mode is not None else None,
                "target": shown(self.target) if self.target is not None else None, "refused": self.why}


def name_parts(name, is_dir=False):
    """An entry name's parts, or Refused: never absolute, never `..`, never a NUL; `.` parts dropped."""
    if "\0" in name:
        raise Refused("a NUL in its name")
    if name.startswith("/"):
        raise Refused("an absolute name")
    if len(os.fsencode(name)) > NAME_BYTES:
        raise Refused(f"a name over {NAME_BYTES} bytes")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise Refused("a `..` in its name (it would lead outside)")
    if len(parts) > DEPTH_MAX:
        raise Refused(f"more than {DEPTH_MAX} folders deep")
    if not parts and not is_dir:
        raise Refused("an empty name")
    return parts


def judge(e):
    """Set e.parts (and e.link_parts), or e.why: what extraction refuses, said the same way by archive.list."""
    try:
        e.parts = name_parts(e.name, e.type == "dir")
        if e.type == "other":
            raise Refused("a device, fifo or other special file: never extracted")
        if e.type == "link":
            t = e.target or ""
            if not t or "\0" in t:
                raise Refused("a link with no target")
            if t.startswith("/"):
                raise Refused("a link to an absolute path")
            if len(os.fsencode(t)) > LINK_BYTES:
                raise Refused("a link target too long")
            here = list(e.parts[:-1])
            for p in t.split("/"):
                if p in ("", "."):
                    continue
                if p == "..":
                    if not here:
                        raise Refused("a link leading outside the folder")
                    here.pop()
                else:
                    here.append(p)
        if e.type == "hardlink":
            e.link_parts = name_parts(e.target or "")
            if not e.link_parts:
                raise Refused("a hard link to nothing")
    except Refused as r:
        e.why, e.parts = str(r), None


class Meter:
    """A file object counting what is read through it. While `window` is set (tar headers being read), more than
    HEADER_MAX bytes since then is a bomb."""

    def __init__(self, f):
        self.f, self.count, self.window = f, 0, None

    def read(self, n=-1):
        if n is None or n < 0:
            n = CHUNK
        b = self.f.read(n)
        self.count += len(b)
        if self.window is not None and self.count - self.window > HEADER_MAX + (64 << 10):
            raise Fatal(f"a tar header over {HEADER_MAX >> 20} MB (pax or long-name): refused")
        return b

    def tell(self):
        return self.count


def _drain(reader, check=None):
    if reader is not None:
        while reader.read(CHUNK):
            if check is not None:
                check()


def entries(raw, kind, comp, path, st, max_entries, check=None, cap="max_entries"):
    """The archive's entries in order (Entry, judged). A file entry's `reader` is read by the consumer (at most to
    its end); whatever it leaves is read through before the next entry, as is the data of a tar member of a kind
    tarfile doesn't know (else tarfile would skip it inside next(), while the header window is open). `cap` names
    max_entries in the refusal."""
    if kind == "single":
        stem = os.path.basename(path)
        low = stem.lower()
        for ext in ("." + comp, ".tgz" if comp == "gz" else None):
            if ext and low.endswith(ext) and len(stem) > len(ext):
                stem = stem[:-len(ext)]
                break
        else:
            stem += ".out"
        e = Entry(stem, "file", None, round(st.st_mtime, 3), stat.S_IMODE(st.st_mode), reader=_decompress(comp, raw))
        judge(e)
        yield e
        return
    if kind == "zip":
        yield from _zip_entries(raw, max_entries, check, cap)
        return
    import tarfile
    meter = Meter(_decompress(comp, raw) if comp else raw)
    meter.window = 0
    tf = tarfile.open(fileobj=meter, mode="r|", encoding="utf-8", errors="surrogateescape")
    n = 0
    while True:
        if check is not None:
            check()
        meter.window = meter.count
        m = tf.next()
        meter.window = None
        tf.members = []   # (stream mode keeps every member: not needed, and unbounded)
        if m is None:
            return
        n += 1
        if n > max_entries:
            raise Fatal(f"more than {max_entries} entries ({cap}): refused")
        t = ("file" if m.isreg() else "dir" if m.isdir() else "link" if m.issym() else
             "hardlink" if m.islnk() else "other")
        e = Entry(m.name, t, m.size if t == "file" else 0, float(m.mtime), stat.S_IMODE(m.mode),
                  target=m.linkname if t in ("link", "hardlink") else None,
                  reader=tf.extractfile(m) if t == "file" else None)
        judge(e)
        yield e
        _drain(e.reader, check)
        if e.reader is None and m.size and m.type not in tarfile.SUPPORTED_TYPES:
            _drain(tf.extractfile(m), check)   # (an unknown kind's data: tarfile reads it as a file's)


CD_RECORD = b"PK\x01\x02"


def _zip_records(raw, rec, limit):
    """How many records a zip's central directory holds (counted from the records themselves, never its end
    record's word for it), stopping past `limit`: zipfile makes a ZipInfo of each, so they are counted first."""
    import struct
    import zipfile
    size = rec[zipfile._ECD_SIZE]
    starts = [rec[zipfile._ECD_LOCATION] - size]
    starts.append(starts[0] - zipfile.sizeEndCentDir64 - zipfile.sizeEndCentDir64Locator)   # (older zipfile)
    for start in starts:
        if start < 0:
            continue
        raw.seek(start)
        if raw.read(4) == CD_RECORD:
            break
    else:
        return 0   # (none, or not where its end says: zipfile refuses it, having made no ZipInfo)
    n = pos = 0
    while pos < size:   # (seeks within the reader's buffer: no system call for most)
        raw.seek(start + pos)
        h = raw.read(46)
        if len(h) < 46 or h[:4] != CD_RECORD:
            break
        n += 1
        if n > limit:
            break
        name, extra, comment = struct.unpack("<HHH", h[28:34])
        pos += 46 + name + extra + comment
    return n


def _zip_entries(raw, max_entries, check, cap="max_entries"):
    import zipfile
    end = getattr(zipfile, "_EndRecData", None)
    if end is None:   # (a Python without it: its central directory can't be measured before it is read)
        raise Fatal("this Python's zipfile can't be checked for bombs: not read")
    raw.seek(0)
    try:
        rec = end(raw)
    except OSError:
        rec = None
    if rec:
        if rec[zipfile._ECD_SIZE] > CD_MAX:
            raise Fatal(f"a central directory over {CD_MAX >> 20} MB: refused")
        n = max(rec[zipfile._ECD_ENTRIES_TOTAL], _zip_records(raw, rec, max_entries))
        if n > max_entries:
            raise Fatal(f"more than {max_entries} entries ({cap}): refused")
    raw.seek(0)
    zf = zipfile.ZipFile(raw)
    infos = zf.infolist()
    if len(infos) > max_entries:
        raise Fatal(f"more than {max_entries} entries ({cap}): refused")
    for info in infos:
        if check is not None:
            check()
        unix = info.create_system == 3 and info.external_attr >> 16
        mode = (info.external_attr >> 16) if unix else 0
        try:
            mtime = float(time.mktime(info.date_time + (0, 0, -1)))
        except (OverflowError, ValueError):
            mtime = None
        if info.is_dir():
            e = Entry(info.filename, "dir", 0, mtime, stat.S_IMODE(mode) if unix else 0o755)
        elif unix and stat.S_ISLNK(mode):
            target = None
            if info.file_size <= LINK_BYTES and not info.flag_bits & 0x1:
                with zf.open(info) as r:
                    target = r.read(LINK_BYTES + 1).decode("utf-8", "surrogateescape")
            e = Entry(info.filename, "link", 0, mtime, 0o777, target=target)
        elif unix and not stat.S_ISREG(mode) and stat.S_IFMT(mode):
            e = Entry(info.filename, "other", info.file_size, mtime, stat.S_IMODE(mode))
        else:
            e = Entry(info.filename, "file", info.file_size, mtime, stat.S_IMODE(mode) if unix else 0o644)
        judge(e)
        if e.why is None and info.flag_bits & 0x1:
            e.why, e.parts = "encrypted: grovy doesn't extract encrypted entries", None
        if e.type == "file" and e.why is None:
            e.reader = _Lazy(zf, info)
        yield e
        if isinstance(e.reader, _Lazy):
            e.reader.close()


class _Lazy:
    """A zip entry's bytes, opened when first read."""

    def __init__(self, zf, info):
        self.zf, self.info, self.r = zf, info, None

    def read(self, n):
        if self.r is None:
            self.r = self.zf.open(self.info)
        return self.r.read(n)

    def close(self):
        if self.r is not None:
            self.r.close()


# ------------------------------------------------------------------------------------------------ extracting
class Extract:
    """One extraction's work, on the job's thread."""

    def __init__(self, grovy, ctx, forbidden):
        self.grovy, self.ctx, self.forbidden = grovy, ctx, forbidden
        a = ctx.args
        self.path, self.to, self.mode = a["path"], a["to"], a["on_conflict"]
        self.max_bytes, self.max_entries = a["max_bytes"], a["max_entries"]
        self.bytes = self.done = self.failed = self.skipped = self.conflicts = 0
        self.total = None
        self.failures, self.conflicted = [], []
        self.nodes = 0              # files, folders and links made in the staging folder (max_entries; NODE_BYTES)
        self.late = 0               # (on_conflict fail) entries in the way that appeared after the check
        self.stack = []             # (name, fd) of the folders down to the last one an entry went into
        self.pending = []           # futures of fsync+close of files (and folders) written
        self.pool = None
        self.next_free = self.next_nodes = 0
        self.umask = _umask()

    def show(self):
        self.ctx.progress(bytes=self.bytes, total=self.total if self.total is not None else unknown(
            "an archive is read once, in order: its size is known at its end"),
            files={"done": self.done, "failed": self.failed, "skipped": self.skipped,
                   "total": self.done + self.failed + self.skipped if self.total is not None
                   else unknown("known once the archive is read")},
            conflicts=self.conflicts)

    def fail(self, message, code="failed"):
        return self.ctx.Failed(message, {"failures": self.failures[:SHOWN], "conflicted": self.conflicted[:SHOWN]},
                               code)

    def entry_failed(self, name, why, n=1):
        self.failed += n
        if len(self.failures) < SHOWN:
            self.failures.append({"path": shown(name), "error": why})
        self.ctx.log({"path": shown(name), "status": "failed", "error": why, **({"entries": n} if n != 1 else {})})

    # ---- the run
    def run(self):
        self.show()
        to_st = lstat_path(self.to)
        merge = to_st is not None
        if merge and not stat.S_ISDIR(to_st.st_mode):
            raise self.fail(f"{self.to} is not a folder", "conflict")
        host = self.to if merge else os.path.dirname(self.to)
        hfd = open_dir(host)
        stage = self.ctx.partial_name("archive" if merge else os.path.basename(self.to))
        self.stage_path = os.path.join(host, stage)
        sfd = None
        try:
            try:
                os.mkdir(stage, 0o700, dir_fd=hfd)
            except BaseException:
                stage = None   # (never ours: never removed)
                raise
            self.ctx.partial(self.stage_path)
            sfd = os.open(stage, DIR_FLAGS, dir_fd=hfd)
            try:
                self.check_free(sfd)
            except Fatal as f:
                raise self.fail(f"{f}: nothing placed")
            self.extract(sfd)
            self.ctx.check()
            if merge:   # (from here on, never cancelled: placing is renames, and half of it would stay)
                self.place_merge(sfd, hfd)
            else:
                os.fchmod(sfd, 0o777 & ~self.umask | 0o700)
                os.fsync(sfd)
                try:
                    rename_noreplace(hfd, stage, hfd, os.path.basename(self.to))
                except FileExistsError:
                    self.conflicted.append(self.to)
                    self.conflicts += 1
                    raise self.fail(f"{self.to} appeared while extracting: nothing placed", "conflict")
                os.fsync(hfd)
                self.ctx.settled(self.stage_path)
                stage = None
        finally:
            if self.pool is not None:
                for f in self.pending:
                    try:
                        f.result()
                    except Exception:
                        pass
                self.pool.shutdown(wait=True)
            if sfd is not None:
                os.close(sfd)
            if stage is not None:
                self.remove_stage(hfd, stage)
            os.close(hfd)
        self.show()
        if self.late:
            raise self.fail(f"{self.late} entries in {self.to} appeared while placing (on_conflict fail): left as "
                            "they were, the rest placed", "conflict")
        if self.failed:
            raise self.fail(f"{self.failed} entries not extracted (each is in the log)")
        return None

    def remove_stage(self, hfd, stage):
        import shutil
        try:
            st = lstat_at(hfd, stage)
            if st is not None and stat.S_ISDIR(st.st_mode):
                shutil.rmtree(stage, dir_fd=hfd)
        except OSError as e:
            self.grovy.log(f"archive {self.ctx.id}: couldn't remove {self.stage_path}: {e}")
            return
        self.ctx.settled(self.stage_path)

    def charged(self):
        """What max_bytes counts: the bytes written, and NODE_BYTES for each file, folder and link made."""
        return self.bytes + self.nodes * NODE_BYTES

    def check_free(self, fd):
        self.next_free, self.next_nodes = self.charged() + FREE_EVERY, self.nodes + FREE_NODES
        try:
            v = os.fstatvfs(fd)
        except OSError:
            return
        if v.f_bavail * v.f_frsize < MIN_FREE:
            raise Fatal(f"the disk is nearly full (less than {MIN_FREE >> 20} MB free): stopped")
        if v.f_files and v.f_favail < MIN_INODES:   # (f_files 0: a file system that doesn't count them)
            raise Fatal(f"the disk is nearly out of inodes (fewer than {MIN_INODES} free): stopped")

    def made(self, fd):
        """One more file, folder or link made (`fd`: on its file system): counted against max_entries and max_bytes,
        and now and then the disk checked."""
        self.nodes += 1
        if self.nodes > self.max_entries:
            raise Fatal(f"more than {self.max_entries} files, folders and links made (max_entries; a folder a "
                        "deeper name needs counts too): refused")
        if self.charged() > self.max_bytes:
            raise Fatal(f"more than {self.max_bytes} bytes (max_bytes; each file, folder and link made counts "
                        f"{NODE_BYTES} more): refused")
        if self.nodes >= self.next_nodes or self.charged() >= self.next_free:
            self.check_free(fd)

    def extract(self, sfd):
        try:
            raw, st = open_file(self.path)
        except OSError as e:
            raise self.fail(f"{self.path}: {e.strerror or e}")
        try:
            try:
                kind, comp = sniff(raw)
                for e in entries(raw, kind, comp, self.path, st, self.max_entries, self.ctx.check):
                    self.ctx.check()
                    if e.why is not None:
                        self.entry_failed(e.name, e.why)
                        continue
                    try:
                        self.put(sfd, e)
                    except Refused as r:
                        self.entry_failed(e.name, str(r))
                    except OSError as x:
                        if x.errno == errno.ENOSPC:
                            raise Fatal("the disk is full: stopped")
                        self.entry_failed(e.name, x.strerror or str(x))
                    self.show()
            except Fatal as f:
                raise self.fail(f"{f}: nothing placed")
            except self.ctx.Cancelled:
                raise
            except self.ctx.Failed:
                raise
            except _damaged_types() as x:
                raise self.fail(f"the archive is damaged ({type(x).__name__}: {x}): nothing placed")
        finally:
            raw.close()
            for _, fd in self.stack:
                os.close(fd)
            self.stack = []
        try:
            self.wait_files()
            self.total = self.bytes   # (read to its end: now it is known)
            self.finish(sfd, "")
            self.wait_files()
        except Fatal as f:
            raise self.fail(f"{f}: nothing placed")
        os.fsync(sfd)

    # ---- one entry into the staging folder
    @staticmethod
    def _down(fd, p, rel):
        try:
            return os.open(p, DIR_FLAGS, dir_fd=fd)
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
                raise Refused(f"{'a link or a file' if e.errno != errno.ENOENT else 'nothing'} is at "
                              f"{shown(rel)}, where a folder goes")
            raise

    def walk(self, sfd, parts):
        """The descriptor of folder `parts` under the staging folder, never following a link: a link or file in the
        way (or nothing) is Refused. The caller closes it (it is never sfd itself)."""
        fd = os.dup(sfd)
        try:
            for i, p in enumerate(parts):
                nfd = self._down(fd, p, "/".join(parts[:i + 1]))
                os.close(fd)
                fd = nfd
            return fd
        except BaseException:
            os.close(fd)
            raise

    def walk_make(self, sfd, parts):
        """walk, making the folders on the way (each counted: made()). The folders down to the last one are kept
        open (self.stack), so the next entry starts from where its path parts from that one's: a deep tree isn't
        walked from its top for each entry. Folders are never removed or replaced while extracting: they stay right."""
        st = self.stack
        k = 0
        while k < len(st) and k < len(parts) and st[k][0] == parts[k]:
            k += 1
        for _, fd in st[k:]:
            os.close(fd)
        del st[k:]
        for i in range(k, len(parts)):
            p, parent = parts[i], st[-1][1] if st else sfd
            try:
                os.mkdir(p, 0o700, dir_fd=parent)
                made = True
            except FileExistsError:
                made = False
            st.append((p, self._down(parent, p, "/".join(parts[:i + 1]))))
            if made:
                self.made(parent)
        return os.dup(st[-1][1] if st else sfd)

    def put(self, sfd, e):
        parts = e.parts
        if e.type == "dir":
            if parts:
                os.close(self.walk_make(sfd, parts))
            return
        dfd = self.walk_make(sfd, parts[:-1])
        try:
            name = parts[-1]
            old = lstat_at(dfd, name)
            if old is not None:   # (a name given twice: the later one wins, as tar does; never a folder)
                if stat.S_ISDIR(old.st_mode):
                    raise Refused("a folder of that name was extracted already")
                os.unlink(name, dir_fd=dfd)
                self.done -= 1
                self.nodes -= 1   # (made again below)
            if e.type == "link":
                os.symlink(e.target, name, dir_fd=dfd)
                self.made(dfd)
            elif e.type == "hardlink":
                fi = self.extracted_file(sfd, e.link_parts)
                try:
                    st = os.fstat(fi)
                    self.write_file(dfd, name, _FdReader(fi), stat.S_IMODE(st.st_mode), st.st_mtime)
                finally:
                    os.close(fi)
            else:
                self.write_file(dfd, name, e.reader, e.mode, e.mtime)
        finally:
            os.close(dfd)
        self.done += 1
        self.ctx.log({"path": shown(e.name), "status": "extracted", "type": e.type})

    def extracted_file(self, sfd, parts):
        """A regular file extracted before (what a hard link may name), opened from the staging folder without
        following a link; anything else is Refused. (The staging folder holds only what was extracted.)"""
        no = Refused("a hard link to something that isn't a file extracted before it")
        try:
            srcd = self.walk(sfd, parts[:-1])
        except Refused:
            raise no
        try:
            fi = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
                         dir_fd=srcd)
        except OSError:
            raise no
        finally:
            os.close(srcd)
        if not stat.S_ISREG(os.fstat(fi).st_mode):
            os.close(fi)
            raise no
        return fi

    def write_file(self, dfd, name, reader, mode, mtime):
        fo = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                     0o600, dir_fd=dfd)
        n = 0
        try:
            self.made(fo)
            while reader is not None:
                self.ctx.check()
                b = reader.read(CHUNK)
                if not b:
                    break
                if self.charged() + len(b) > self.max_bytes:
                    raise Fatal(f"more than {self.max_bytes} bytes (max_bytes; each file, folder and link made "
                                f"counts {NODE_BYTES} more): refused")
                view = memoryview(b)
                while view:
                    view = view[os.write(fo, view):]
                n += len(b)
                self.bytes += len(b)
                if self.charged() >= self.next_free:
                    self.check_free(fo)
                self.show()
                if pace is not None:
                    pace(self.ctx)
            m = (mode or 0) & 0o755 | 0o600
            if not m & 0o100:
                m &= ~0o111
            os.fchmod(fo, m)
            if mtime is not None:
                try:
                    os.utime(fo, (mtime, mtime))
                except (OSError, OverflowError, ValueError):
                    pass
        except BaseException:
            os.close(fo)
            raise
        self.sync_later(fo)

    def sync_later(self, fo):
        """fsync then close `fo` on the pool (the file system commits concurrent ones together); at most INFLIGHT
        waiting at once."""
        if self.pool is None:
            from concurrent.futures import ThreadPoolExecutor
            self.pool = ThreadPoolExecutor(16, thread_name_prefix="grovy-archive-sync")

        def one():
            try:
                os.fsync(fo)
            finally:
                os.close(fo)
        self.pending.append(self.pool.submit(one))
        if len(self.pending) >= INFLIGHT:
            self.wait_files()

    def wait_files(self):
        pending, self.pending = self.pending, []
        for f in pending:
            try:
                f.result()
            except OSError as e:   # (an fsync that failed: the extraction fails, nothing placed)
                raise Fatal(f"a file couldn't be written to disk (fsync: {e.strerror or e})")

    def finish(self, dfd, rel):
        """Once everything is out, the staging tree walked from descriptors (no link followed; nothing kept but the
        path down): every link resolved inside the staging folder (links to links too), one leading outside it
        removed and refused; every folder given its mode (the umask's default; always yours to read, write and
        enter) and fsynced on the pool."""
        root = os.path.realpath(self.stage_path)
        for name in sorted(os.listdir(dfd)):
            self.ctx.check()
            r = f"{rel}/{name}" if rel else name
            st = lstat_at(dfd, name)
            if st is None:
                continue
            if stat.S_ISLNK(st.st_mode):
                real = resolve(os.path.join(self.stage_path, r))
                if real is None:
                    os.unlink(name, dir_fd=dfd)
                    self.done -= 1
                    self.entry_failed(r, f"a chain of more than {LINK_HOPS} links (no system follows it)")
                elif real != root and not real.startswith(root + "/"):
                    os.unlink(name, dir_fd=dfd)
                    self.done -= 1
                    self.entry_failed(r, "a link leading outside the folder (through another link)")
            elif stat.S_ISDIR(st.st_mode):
                cfd = self._down(dfd, name, r)
                try:
                    self.finish(cfd, r)
                    os.fchmod(cfd, 0o777 & ~self.umask | 0o700)
                except BaseException:
                    os.close(cfd)
                    raise
                self.sync_later(cfd)

    @staticmethod
    def below(dfd, name):
        """The files and links in staged folder `name` (what skipping it costs), counted from descriptors."""
        try:
            fd = os.open(name, DIR_FLAGS, dir_fd=dfd)
        except OSError:
            return 0
        n = 0
        try:
            for c in os.listdir(fd):
                st = lstat_at(fd, c)
                if st is not None:
                    n += Extract.below(fd, c) if stat.S_ISDIR(st.st_mode) else 1
        finally:
            os.close(fd)
        return n

    # ---- placing into a folder that exists
    def place_merge(self, sfd, tfd):
        self.precheck(sfd, tfd, "")
        if self.conflicted and self.mode == "fail":
            for p in self.conflicted[:SHOWN]:
                self.ctx.log({"path": shown(p), "status": "conflict"})
            raise self.fail(f"{len(self.conflicted)} already in {self.to} (on_conflict fail: nothing placed)",
                            "conflict")
        self.conflicted = []
        self.merge(sfd, tfd, "")
        os.fsync(tfd)

    def precheck(self, sfd, tfd, rel):
        """Every staged name with something at the destination that isn't a folder where a folder goes."""
        stage = os.path.basename(self.stage_path)
        for name in sorted(os.listdir(sfd)):
            if not rel and name == stage:
                continue
            r = f"{rel}/{name}" if rel else name
            s, d = lstat_at(sfd, name), lstat_at(tfd, name)
            if d is None:
                continue
            if stat.S_ISDIR(s.st_mode) and stat.S_ISDIR(d.st_mode):
                try:
                    cs = os.open(name, DIR_FLAGS, dir_fd=sfd)
                except OSError:
                    continue
                try:
                    ct = os.open(name, DIR_FLAGS, dir_fd=tfd)
                except OSError:
                    os.close(cs)
                    continue
                try:
                    st = os.fstat(ct)
                    if (st.st_dev, st.st_ino) in self.forbidden:
                        continue   # (never looked into: merge fails it, OWN)
                    self.precheck(cs, ct, r)
                finally:
                    os.close(cs)
                    os.close(ct)
                continue
            self.conflicted.append(os.path.join(self.to, r))

    def merge(self, sfd, tfd, rel):
        """Each staged name into `to`: never cancelled (half a placement would stay), each folder walked into fsynced
        and closed when its merge ends."""
        stage = os.path.basename(self.stage_path)
        for name in sorted(os.listdir(sfd)):
            if not rel and name == stage:
                continue
            r = f"{rel}/{name}" if rel else name
            s = lstat_at(sfd, name)
            isdir = stat.S_ISDIR(s.st_mode)
            d = lstat_at(tfd, name)
            if d is None:
                try:
                    rename_noreplace(sfd, name, tfd, name)
                    continue
                except FileExistsError:
                    d = lstat_at(tfd, name)
                except OSError as e:
                    n = self.below(sfd, name) if isdir else 1
                    self.done -= n
                    self.entry_failed(r, e.strerror or str(e), n)
                    continue
            if d is None:
                continue
            if isdir and stat.S_ISDIR(d.st_mode):
                try:
                    ct = os.open(name, DIR_FLAGS, dir_fd=tfd)
                except OSError as e:
                    n = self.below(sfd, name)
                    self.done -= n
                    self.entry_failed(r, f"not a folder at the destination ({e.strerror})", n)
                    continue
                try:
                    st = os.fstat(ct)
                    if (st.st_dev, st.st_ino) in self.forbidden:
                        n = self.below(sfd, name)
                        self.done -= n
                        self.entry_failed(r, OWN, n)
                        continue
                    cs = os.open(name, DIR_FLAGS, dir_fd=sfd)
                    try:
                        self.merge(cs, ct, r)
                    finally:
                        os.close(cs)
                    os.fsync(ct)
                finally:
                    os.close(ct)
                continue
            n = self.below(sfd, name) if isdir else 1   # (what failing or skipping it costs)
            self.conflicts += 1
            if self.mode == "skip":
                self.done -= n
                self.skipped += n
                self.ctx.log({"path": shown(r), "status": "skipped", "error": "already at the destination",
                              **({"entries": n} if n != 1 else {})})
                continue
            if self.mode == "fail":   # (appeared since the check: left as it is, the rest placed)
                self.done -= n
                self.late += n
                if len(self.conflicted) < SHOWN:
                    self.conflicted.append(os.path.join(self.to, r))
                self.ctx.log({"path": shown(r), "status": "conflict", "error": "appeared while placing: left as it is",
                              **({"entries": n} if n != 1 else {})})
                continue
            if stat.S_ISDIR(d.st_mode) or isdir:
                self.done -= n
                self.entry_failed(r, "a folder is in the way (replace replaces files, not folders)"
                                  if stat.S_ISDIR(d.st_mode) else "a file is where this folder goes", n)
                continue
            try:
                os.replace(name, name, src_dir_fd=sfd, dst_dir_fd=tfd)
                self.ctx.log({"path": shown(r), "status": "replaced"})
            except OSError as e:
                self.done -= 1
                self.entry_failed(r, e.strerror or str(e))
        self.show()


def resolve(path):
    """os.path.realpath (not strict: what doesn't exist is taken as named), but following at most LINK_HOPS links,
    as the kernel does (ELOOP): None past that. realpath has no limit, so a chain l4000 -> ... -> l0 costs N²/2."""
    parts, pending, hops = [], list(reversed(path.split("/"))), 0
    while pending:
        p = pending.pop()
        if p in ("", "."):
            continue
        if p == "..":
            if parts:
                parts.pop()
            continue
        here = "/" + "/".join(parts + [p])
        try:
            st = os.lstat(here)
        except OSError:
            parts.append(p)
            continue
        if not stat.S_ISLNK(st.st_mode):
            parts.append(p)
            continue
        hops += 1
        if hops > LINK_HOPS:
            return None
        try:
            target = os.readlink(here)
        except OSError:
            parts.append(p)
            continue
        if target.startswith("/"):
            parts = []
        pending.extend(reversed(target.split("/")))
    return "/" + "/".join(parts)


class _FdReader:
    def __init__(self, fd):
        self.fd = fd

    def read(self, n):
        return os.read(self.fd, n)


def lstat_path(p):
    try:
        return os.lstat(p)
    except OSError:
        return None


# ------------------------------------------------------------------------------------------------ making
class Create:
    """One archive.new's work, on the job's thread."""

    def __init__(self, grovy, ctx, forbidden):
        self.grovy, self.ctx, self.forbidden = grovy, ctx, forbidden
        a = ctx.args
        self.path, self.sources, self.format, self.if_absent = a["path"], a["from"], a["format"], a["if_absent"]
        self.bytes = self.done = self.failed = 0
        self.total = self.count = 0
        self.failures, self.changed = [], []

    def show(self, counted=True):
        self.ctx.progress(bytes=self.bytes, total=self.total if counted else unknown("counting"),
                          files={"done": self.done, "failed": self.failed, "skipped": 0,
                                 "total": self.count if counted else unknown("counting")},
                          conflicts=0, changed=len(self.changed))

    def entry_failed(self, name, why):
        self.failed += 1
        if len(self.failures) < SHOWN:
            self.failures.append({"path": shown(name), "error": why})
        self.ctx.log({"path": shown(name), "status": "failed", "error": why})

    # ---- counting first: the total, for progress
    def count_tree(self, pfd, name):
        self.ctx.check()
        st = lstat_at(pfd, name)
        if st is None:
            return
        if not stat.S_ISDIR(st.st_mode):
            self.count += 1
            self.total += st.st_size if stat.S_ISREG(st.st_mode) else 0
            return
        if (st.st_dev, st.st_ino) in self.forbidden:
            return
        try:
            fd = os.open(name, DIR_FLAGS, dir_fd=pfd)
        except OSError:
            return
        try:
            for n in sorted(os.listdir(fd)):
                self.count_tree(fd, n)
        finally:
            os.close(fd)

    def run(self):
        self.show(False)
        for src in self.sources:
            pfd = open_dir(os.path.dirname(src))
            try:
                self.count_tree(pfd, os.path.basename(src))
            finally:
                os.close(pfd)
        self.show()
        folder, name = os.path.split(self.path)
        ofd = open_dir(folder)
        tmp = self.ctx.partial_name(name)
        made = False
        try:
            fo = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                         0o600, dir_fd=ofd)
            made = True
            self.ctx.partial(os.path.join(folder, tmp))
            with os.fdopen(fo, "wb") as out:
                self.write(out)
                out.flush()
                os.fchmod(out.fileno(), 0o666 & ~_umask())
                os.fsync(out.fileno())
            if self.if_absent:
                try:
                    os.link(tmp, name, src_dir_fd=ofd, dst_dir_fd=ofd, follow_symlinks=False)
                except FileExistsError:
                    raise self.ctx.Failed(f"{self.path} appeared meanwhile: not replaced (if_absent)",
                                          {"failures": self.failures[:SHOWN]}, "conflict")
                except OSError as e:
                    if e.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.EXDEV):
                        raise
                    rename_noreplace(ofd, tmp, ofd, name)
            else:
                os.rename(tmp, name, src_dir_fd=ofd, dst_dir_fd=ofd)
            os.fsync(ofd)
            self.grovy.invalidate(f"archive:{self.path}")   # (a watch of archive.list on it hears)
        finally:
            if made:
                try:
                    os.unlink(tmp, dir_fd=ofd)
                except OSError:
                    pass
                self.ctx.settled(os.path.join(folder, tmp))
            os.close(ofd)
        self.show()
        if self.failed or self.changed:
            bits = ([f"{self.failed} not archived"] if self.failed else []) + (
                [f"{len(self.changed)} changed while read (stored as read)"] if self.changed else [])
            raise self.ctx.Failed(f"{self.path} made, but {', '.join(bits)}: each is in the log",
                                  {"failures": self.failures[:SHOWN], "changed_files": self.changed[:SHOWN]})
        return None

    def write(self, out):
        fmt = self.format
        if fmt in SINGLE:
            src = self.sources[0]
            pfd = open_dir(os.path.dirname(src))
            try:
                fi, st = self.open_source(pfd, os.path.basename(src), src)
            finally:
                os.close(pfd)
            try:
                if fmt == "gz":
                    import gzip
                    w = gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=int(st.st_mtime))
                elif fmt == "bz2":
                    import bz2
                    w = bz2.BZ2File(out, "wb")
                else:
                    import lzma
                    w = lzma.LZMAFile(out, "wb")
                with w:
                    r = _SourceReader(self, fi, st, src)
                    while True:
                        b = r.read(CHUNK)
                        if not b:
                            break
                        w.write(b)
                    r.finish()
                self.done += 1
                self.ctx.log({"path": shown(os.path.basename(src)), "status": "done", "bytes": st.st_size})
            finally:
                os.close(fi)
            return
        if fmt == "zip":
            import zipfile
            with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
                self.add_all(_ZipSink(zf))
            return
        import tarfile
        comp = TAR_COMP[fmt]
        with tarfile.open(fileobj=out, mode="w|" + (comp or ""), format=tarfile.PAX_FORMAT, encoding="utf-8",
                          errors="surrogateescape") as tf:
            self.add_all(_TarSink(tf))

    def add_all(self, sink):
        for src in self.sources:
            pfd = open_dir(os.path.dirname(src))
            try:
                self.add(sink, pfd, os.path.basename(src), os.path.basename(src))
            finally:
                os.close(pfd)

    def open_source(self, pfd, name, shown_name):
        st0 = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        fi = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0), dir_fd=pfd)
        st = os.fstat(fi)
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (st0.st_dev, st0.st_ino):
            os.close(fi)
            raise Refused("it changed before it was read (not the same regular file)")
        os.set_blocking(fi, True)
        return fi, st

    def add(self, sink, pfd, name, arc):
        self.ctx.check()
        try:
            st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        except OSError as e:
            return self.entry_failed(arc, e.strerror or str(e))
        try:
            if stat.S_ISDIR(st.st_mode):
                if (st.st_dev, st.st_ino) in self.forbidden:
                    return self.entry_failed(arc, OWN)
                try:
                    fd = os.open(name, DIR_FLAGS, dir_fd=pfd)
                except OSError as e:
                    return self.entry_failed(arc, e.strerror or str(e))
                try:
                    if os.fstat(fd).st_ino != st.st_ino:
                        return self.entry_failed(arc, "it changed before it was read")
                    sink.dir(arc, st)
                    try:
                        names = sorted(os.listdir(fd))
                    except OSError as e:
                        return self.entry_failed(arc, e.strerror or str(e))
                    for n in names:
                        self.add(sink, fd, n, f"{arc}/{n}")
                finally:
                    os.close(fd)
                return
            if stat.S_ISLNK(st.st_mode):
                try:
                    target = os.readlink(name, dir_fd=pfd)
                except OSError as e:
                    return self.entry_failed(arc, e.strerror or str(e))
                sink.link(arc, st, target)
            elif stat.S_ISREG(st.st_mode):
                try:
                    fi, st = self.open_source(pfd, name, arc)
                except OSError as e:
                    return self.entry_failed(arc, e.strerror or str(e))
                try:
                    r = _SourceReader(self, fi, st, arc)
                    sink.file(arc, st, r)   # (an error writing the archive: the job fails)
                    r.finish()
                finally:
                    os.close(fi)
            else:
                return self.entry_failed(arc, "not a file, folder or link: not archived")
        except Refused as r:   # (before anything of it was written)
            return self.entry_failed(arc, str(r))
        self.done += 1
        self.ctx.log({"path": shown(arc), "status": "done"})
        self.show()


class _SourceReader:
    """A source file's bytes, exactly the size its stat gave (a tar header says it first): padded with zeros if it
    shrank, cut if it grew; either way (or a new mtime) it is listed as changed."""

    def __init__(self, job, fd, st, arc):
        self.job, self.fd, self.st, self.arc, self.left, self.short = job, fd, st, arc, st.st_size, False
        self.error = None

    def read(self, n=-1):
        self.job.ctx.check()
        if n is None or n < 0:
            n = CHUNK
        n = min(n, self.left, CHUNK)
        if n <= 0:
            return b""
        parts, got = [], 0
        while got < n and not self.short:   # (exactly n: a tar copies whole blocks)
            try:
                b = os.read(self.fd, n - got)
            except OSError as e:
                self.error = e.strerror or str(e)
                b = b""
            if not b:
                self.short = True
                break
            parts.append(b)
            got += len(b)
        if got < n:
            parts.append(b"\0" * (n - got))
        b = b"".join(parts)
        self.left -= len(b)
        self.job.bytes += len(b)
        self.job.show()
        if pace is not None:
            pace(self.job.ctx)
        return b

    def finish(self):
        after = os.fstat(self.fd)
        if self.short or (after.st_size, after.st_mtime_ns) != (self.st.st_size, self.st.st_mtime_ns):
            self.job.changed.append(shown(self.arc))
            self.job.ctx.log({"path": shown(self.arc), "status": "changed",
                              "error": f"it couldn't be read whole ({self.error}): stored padded with zeros"
                              if self.error else "it changed while it was read: stored as read"})


class _TarSink:
    def __init__(self, tf):
        self.tf = tf

    def _info(self, arc, st, t):
        import tarfile
        ti = tarfile.TarInfo(arc)
        ti.type, ti.mode, ti.mtime = t, stat.S_IMODE(st.st_mode), int(st.st_mtime)
        ti.uid, ti.gid = st.st_uid, st.st_gid
        return ti

    def dir(self, arc, st):
        import tarfile
        self.tf.addfile(self._info(arc, st, tarfile.DIRTYPE))

    def link(self, arc, st, target):
        import tarfile
        ti = self._info(arc, st, tarfile.SYMTYPE)
        ti.linkname = target
        self.tf.addfile(ti)

    def file(self, arc, st, reader):
        import tarfile
        ti = self._info(arc, st, tarfile.REGTYPE)
        ti.size = st.st_size
        self.tf.addfile(ti, reader)


class _ZipSink:
    def __init__(self, zf):
        self.zf = zf

    def _info(self, arc, st, mode_bits):
        import zipfile
        try:
            arc.encode("utf-8")
        except UnicodeEncodeError:
            raise Refused("a name that isn't UTF-8 can't go in a zip")
        t = time.localtime(max(st.st_mtime, 315532800))
        zi = zipfile.ZipInfo(arc, date_time=(max(1980, min(t.tm_year, 2107)),) + tuple(t[1:6]))
        zi.create_system = 3
        zi.external_attr = (mode_bits & 0xFFFF) << 16
        return zi

    def dir(self, arc, st):
        zi = self._info(arc + "/", st, stat.S_IFDIR | stat.S_IMODE(st.st_mode))
        zi.external_attr |= 0x10
        self.zf.writestr(zi, b"")

    def link(self, arc, st, target):
        import zipfile
        zi = self._info(arc, st, stat.S_IFLNK | 0o777)
        zi.compress_type = zipfile.ZIP_STORED
        self.zf.writestr(zi, os.fsencode(target))

    def file(self, arc, st, reader):
        import zipfile
        zi = self._info(arc, st, stat.S_IFREG | stat.S_IMODE(st.st_mode))
        zi.compress_type = zipfile.ZIP_DEFLATED
        with self.zf.open(zi, "w", force_zip64=st.st_size >= (1 << 31)) as w:
            while True:
                b = reader.read(CHUNK)
                if not b:
                    break
                w.write(b)


# ------------------------------------------------------------------------------------------------ the plugin
def cleanup(grovy):
    """After a restart: a job's partial outputs (files, and an extraction's staging folder: only names
    partial_name gave this very job) go."""
    import shutil

    def run(record, paths):
        suffix = f".grovy-{record['id']}.part"
        for p in paths:
            base = os.path.basename(p)
            if not (base.startswith(".") and base.endswith(suffix)):
                continue
            try:
                st = os.lstat(p)
                if stat.S_ISDIR(st.st_mode):
                    shutil.rmtree(p)   # (fd-based on Linux: never follows a link inside)
                else:
                    os.unlink(p)
            except FileNotFoundError:
                pass
            except OSError as e:
                grovy.log(f"archive {record['id']}: couldn't remove partial {p!r}: {e}")
    return run


def search_hits(result, q):
    """search.find's archive jobs (docs/DESIGN.md, "Search"): every word in its archive, destination or state."""
    out = []
    for j in result:
        score = q.match(j.get("path"), j.get("to"), j.get("op"), j.get("state"), j["job"], "archive")
        if score:
            what = "making" if j.get("op") == "new" else "extracting"
            out.append({"kind": "archive", "title": f"{what} {j.get('path')}", "score": score, "id": "archive:" + j["job"],
                        "snippet": f"{j['job']} · {j.get('state')}", "data": {"job": j["job"], "state": j.get("state")},
                        "actions": [{"label": "details", "cmd": "archive.job.get", "args": {"job": j["job"]}},
                                    {"label": "cancel", "cmd": "archive.job.cancel", "args": {"job": j["job"]}}]})
    return out


SEARCH = {"kinds": ["archive"], "args": lambda q: {}, "hits": search_hits, "budget": 3}


def setup(grovy):
    def run(ctx):
        forbidden = frozenset() if ctx.owner == "user" else frozenset(grovy.own_folders())
        if ctx.args.get("op") == "open":
            return Extract(grovy, ctx, forbidden).run()
        return Create(grovy, ctx, forbidden).run()

    def present(view, record):
        for k in ("from", "to", "on_conflict", "if_absent", "max_bytes", "max_entries", "changed"):
            view.setdefault(k, None)   # (both kinds give the same fields: a list of them is a table)
        if view.get("state") == "interrupted" and isinstance(view.get("bytes"), int):
            view["bytes"] = unknown("grovyd stopped meanwhile: its partial output was removed, nothing was placed "
                                    "by an extraction that hadn't finished")
        return view
    jobs = grovy.jobs("job", run, cleanup=cleanup(grovy), prefix="archive.job", present=present)
    PATH = {"$ref": "grovy:path"}
    JOB = {"$ref": "archive:job"}
    KNOWN_INT = {"type": ["integer", "object"], "description": "a number, or {\"$unknown\": {reason}}"}
    RECORD = {"type": "object", "required": ["job", "state", "op", "path"], "properties": {
        "job": {"type": "string"},
        "state": {"enum": ["queued", "running", "done", "failed", "cancelled", "interrupted"]},
        "op": {"enum": ["new", "open"], "description": "new: making an archive; open: extracting one"},
        "path": {"type": "string", "description": "the archive"},
        "from": {"type": ["array", "null"], "items": {"type": "string"}, "description": "(new) its sources"},
        "to": {"type": ["string", "null"], "description": "(open) the folder it extracts into"},
        "format": {"type": "string"}, "on_conflict": {"type": ["string", "null"]},
        "if_absent": {"type": ["boolean", "null"]},
        "who": {"type": ["string", "null"]},
        "created": {"type": ["number", "null"], "format": "time"},
        "started": {"type": ["number", "null"], "format": "time"},
        "ended": {"type": ["number", "null"], "format": "time"},
        "bytes": dict(KNOWN_INT, format="bytes", description="bytes read (new) or written (open) so far"),
        "total": dict(KNOWN_INT, format="bytes"),
        "files": {"type": "object", "description": "files and links: done, failed (refused included), skipped"},
        "conflicts": {"type": "integer"},
        "changed": {"type": ["integer", "null"], "description": "(new) files that changed while they were read"},
        "max_bytes": {"type": ["integer", "null"]}, "max_entries": {"type": ["integer", "null"]},
        "error": {"type": ["object", "null"]}, "log": {"type": ["object", "null"]},
        "result": {"type": ["object", "null"]}, "watch": {"type": "object"}, "cancel": {"type": "object"},
        "failures": {"type": "array", "description": f"(failed) the first {SHOWN} entries not done, and why"},
        "conflicted": {"type": "array", "description": f"(conflict) the first {SHOWN} paths in the way"},
        "changed_files": {"type": "array", "description": f"(new) the first {SHOWN} files that changed"},
        "log_full": {"type": "string"}}}

    grovy.type("job", {"type": "string", "maxLength": 32}, resolve=jobs.resolve, complete=jobs.complete,
               listed_by="job.list", doc="an archive job's id (archive job list)")

    @grovy.define("new", args={"type": "object", "required": ["path", "from"], "additionalProperties": False,
                               "properties": {
        "path": dict(PATH, description="the archive to make (its extension gives the format unless --format does)"),
        "from": {"type": "array", "items": PATH, "minItems": 1, "maxItems": 1000,
                 "description": "files and folders to put in it, each under its own name (a folder with all inside)"},
        "format": {"enum": FORMATS, "description": "tar, tar.gz, tar.bz2, tar.xz, zip; gz, bz2, xz: one file "
                                                   "compressed (default: from the path's extension)"},
        "if_absent": {"type": "boolean", "default": True,
                      "description": "only if nothing is at path (else conflict); false replaces a file there"}}},
        handles=True, positional=["path", "from"],
        returns={"type": "object", "required": ["job", "state", "log", "result", "cancel"]},
        doc="Make an archive (tar, tar.gz/bz2/xz, zip, or one file gz/bz2/xz) of files and folders, as a job: "
            "answers at once with its id, state watch, log, result promise and cancel. Links are stored as links.")
    def new(call):
        a = call.args
        path, srcs = a["path"], a["from"]
        fmt = a.get("format") or format_of(path)
        if fmt is None:
            raise grovy.Error("invalid", f"{path}: which format? (an extension such as .tar.gz or .zip, or --format "
                                         f"{'|'.join(FORMATS)})")
        names = set()
        kinds = []
        for s in srcs:
            try:
                st = os.lstat(s)
            except OSError as e:
                raise os_error(grovy, s, e)
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                raise grovy.Error("invalid", f"{s}: not a file or a folder")
            base = os.path.basename(s)
            if not base:
                raise grovy.Error("invalid", f"{s}: has no name to store it under")
            if base in names:
                raise grovy.Error("invalid", f"two sources named {base!r}: they would be one in the archive")
            names.add(base)
            if path == s or path.startswith(s.rstrip("/") + "/"):
                raise grovy.Error("invalid", f"{path} is inside {s}: the archive would hold itself")
            kinds.append(stat.S_ISDIR(st.st_mode))
        if fmt in SINGLE and (len(srcs) != 1 or kinds[0]):
            raise grovy.Error("invalid", f"{fmt} compresses one file: for folders or several files, use tar.{fmt}")
        trees = [s for s, d in zip(srcs, kinds) if d]
        if trees:
            d, why = grovy.authorize(call, [("grovy:tree", s) for s in trees])
            if d != "allow":
                raise grovy.Error("denied", f"archive.new: a folder, and the grants "
                                            f"{'ask about' if d == 'ask' else 'refuse'} something inside it ({why})",
                                  {"decision": d})
        parent = os.path.dirname(path)
        if not os.path.isdir(parent):
            raise grovy.Error("not_found", f"{parent}: no such folder")
        here = lstat_path(path)
        if here is not None:
            if stat.S_ISDIR(here.st_mode):
                raise grovy.Error("conflict", f"{path} is a folder", {"path": "dir"})
            if a["if_absent"]:
                raise grovy.Error("conflict", f"{path} already exists (--no-if-absent replaces it)", {"path": "file"})
        return jobs.new(call, {"op": "new", "path": path, "from": list(srcs), "format": fmt,
                               "if_absent": a["if_absent"]},
                        progress={"bytes": 0, "total": unknown("counting"), "conflicts": 0, "changed": 0,
                                  "files": {"done": 0, "failed": 0, "skipped": 0, "total": unknown("counting")}})

    def check_archive(p):
        try:
            raw, st = open_file(p)
        except FileNotFoundError:
            raise grovy.Error("not_found", f"{p}: no such file")
        except Fatal as f:
            raise grovy.Error("invalid", str(f))
        except OSError as e:
            raise os_error(grovy, p, e)
        try:
            kind, comp = sniff(raw)
        except Fatal as f:
            raw.close()
            raise grovy.Error("invalid", f"{p}: {f}")
        except BaseException:
            raw.close()
            raise
        return raw, st, kind, comp

    def label(kind, comp):
        return {"tar": "tar" + (f".{comp}" if comp else ""), "zip": "zip", "single": comp}[kind]

    @grovy.define("open", args={"type": "object", "required": ["path", "to"], "additionalProperties": False,
                                "properties": {
        "path": dict(PATH, description="the archive (its format is read from its first bytes)"),
        "to": dict(PATH, description="the folder to extract into (made if it doesn't exist; merged into if it does)"),
        "on_conflict": {"enum": ["fail", "skip", "replace"], "default": "fail",
                        "description": "something already in `to`: fail (checked first: nothing placed), skip it, "
                                       "or replace it (files only)"},
        "max_bytes": {"type": "integer", "minimum": 0, "maximum": BYTES_MAX, "default": BYTES_DEFAULT,
                      "description": "bytes it may write at most (more: it stops, nothing placed)"},
        "max_entries": {"type": "integer", "minimum": 1, "maximum": ENTRIES_MAX, "default": ENTRIES_DEFAULT,
                        "description": "entries the archive may have at most"}}},
        handles=True, positional=["path", "to"],
        returns={"type": "object", "required": ["job", "state", "log", "result", "cancel"]},
        doc="Extract an archive (tar, tar.gz/bz2/xz, zip, gz/bz2/xz) into a folder, safely, as a job: nothing "
            "outside the folder, no devices, links checked, size and count capped; everything is placed at the "
            "end or not at all. Answers at once with its id, state watch, log, result promise and cancel.")
    def open_(call):
        a = call.args
        raw, st, kind, comp = check_archive(a["path"])
        raw.close()
        to = a["to"]
        here = lstat_path(to)
        if here is not None and not stat.S_ISDIR(here.st_mode):
            raise grovy.Error("conflict", f"{to} is a file (to is the folder to extract into)", {"to": "file"})
        if here is None and not os.path.isdir(os.path.dirname(to)):
            raise grovy.Error("not_found", f"{os.path.dirname(to)}: no such folder")
        d, why = grovy.authorize(call, [("grovy:tree", to)])
        if d != "allow":
            raise grovy.Error("denied", f"archive.open: the grants {'ask about' if d == 'ask' else 'refuse'} "
                                        f"something inside {to} ({why})", {"decision": d})
        return jobs.new(call, {"op": "open", "path": a["path"], "to": to, "format": label(kind, comp),
                               "on_conflict": a["on_conflict"], "max_bytes": a["max_bytes"],
                               "max_entries": a["max_entries"]},
                        progress={"bytes": 0, "total": unknown("counting"), "conflicts": 0,
                                  "files": {"done": 0, "failed": 0, "skipped": 0, "total": unknown("counting")}})

    ENTRY = {"type": "object", "required": ["name", "type", "size", "mtime", "mode", "target", "refused"],
             "properties": {
                 "name": {"type": "string"},
                 "type": {"enum": ["file", "dir", "link", "hardlink", "other"]},
                 "size": {"type": ["integer", "null"], "format": "bytes",
                          "description": "bytes (null: a compressed file's size isn't known before it is read)"},
                 "mtime": {"type": ["number", "null"], "format": "time"},
                 "mode": {"type": ["string", "null"]},
                 "target": {"type": ["string", "null"], "description": "a link's target, as stored"},
                 "refused": {"type": ["string", "null"], "description": "why archive.open would refuse it"}}}

    @grovy.define("list", args={"type": "object", "required": ["path"], "additionalProperties": False,
                                "properties": {
        "path": dict(PATH, description="the archive"),
        "where": grovy.fn(ENTRY, "only the entries for which this twig gives true, e.g. '_.refused != null'"),
        "limit": {"type": "integer", "minimum": 1, "maximum": LIST_MAX, "default": LIST_LIMIT,
                  "description": "entries read for a page at most (fewer if the call's time runs out)"},
        "after": {"type": "integer", "minimum": 0,
                  "description": "the next of the page before: go on from there (the archive is read again "
                                 "from its start up to there)"}}},
        read=True, positional=["path"], depends=["archive:{path}"],
        returns={"type": "object", "required": ["format", "items", "next"], "properties": {
            "format": {"type": "string"}, "items": {"type": "array", "items": ENTRY},
            "next": {"type": ["integer", "null"], "description": "null: that was all; else pass it as after"}}},
        doc="An archive's entries, in order, a page at a time ({format, items, next}): name, type, size, mtime, "
            "mode, a link's target, and why extracting would refuse it (refused).")
    def list_(call):
        a = call.args
        raw, st, kind, comp = check_archive(a["path"])
        after, limit = a.get("after") or 0, a["limit"]
        stop_at = call.deadline - 3
        items, i, nxt = [], 0, None
        try:
            # (a zip's whole central directory is parsed for any page: at most LIST_ZIP entries; a tar is streamed)
            cap = (LIST_ZIP, "the most archive.list reads of a zip") if kind == "zip" else (ENTRIES_MAX, "listing")
            for e in entries(raw, kind, comp, a["path"], st, cap[0], cap=cap[1]):
                if i >= after:
                    if len(items) >= limit or time.monotonic() > stop_at:
                        nxt = i
                        break
                    items.append(e.view())
                i += 1
        except Fatal as f:
            raise grovy.Error("failed", f"{a['path']}: {f}")
        except _damaged_types() as x:
            raise grovy.Error("failed", f"{a['path']}: the archive is damaged ({type(x).__name__}: {x})",
                              {"items": items[:SHOWN], "read": i})
        finally:
            raw.close()
        if nxt is not None and nxt == after and not items:
            raise grovy.Error("unavailable", f"{a['path']}: reading up to entry {after} took the whole call: list "
                                             "it on this machine (its terminal), or extract it")
        return {"format": label(kind, comp), "items": grovy.where(call, items, label=lambda x: x["name"]),
                "next": nxt}

    @grovy.define("job.get", args={"job": JOB}, read=True, depends=["archive.job:{job}"], returns=RECORD,
                  positional=["job"], doc="One archive job: state, bytes, files done/failed/skipped, its log and "
                                          "result. Watch it to follow it.")
    def job_get(call):
        return jobs.get(call, call.args["job"])

    @grovy.define("job.list", args={"type": "object", "properties": {
                      "where": grovy.fn(input=RECORD, doc="only those for which this twig gives true"),
                      "sort_by": grovy.fn(input=RECORD, doc="order by this twig's value, e.g. '-_.created'")}},
                  read=True, depends=["archive.job"], returns={"type": "array", "items": RECORD}, search=SEARCH,
                  columns=["job", "op", "state", "bytes", "path"],
                  doc="Your archive jobs (all of them, for you), oldest first.")
    def job_list(call):
        return grovy.where(call, jobs.list(call), label=lambda j: j.get("job"))

    @grovy.define("job.cancel", args={"job": JOB}, positional=["job"], returns=RECORD,
                  doc="Stop an archive job: nothing it hadn't placed stays (an extraction places everything at "
                      "its end; once it is placing, it is too late: it finishes).")
    def job_cancel(call):
        return jobs.cancel(call, call.args["job"])

    @grovy.define("job.remove", args={"job": JOB}, positional=["job"], destructive=True,
                  doc="Forget a finished archive job (what it made stays).")
    def job_remove(call):
        return jobs.remove(call, call.args["job"])
