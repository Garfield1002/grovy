"""Appearance state: the themes and page extensions the user turns on or off in ⚙, plus the vetted reader for the
CSS/JS files the page is built from. This is persistent, per-device state with its own file I/O and locks (never
Store.lock); grovyd's load_index() reads it to assemble the page, and the HTTP API mutates it (set_theme,
set_extension)."""
import json
import os
import re
import stat
import sys
import threading

from grovylib import core


CUSTOM_MAX = 256 * 1024
# What is added to the page: grovy's built-in extensions (extensions/*.js in the grovy folder), then the user's own
# files from their config folder (never overwritten by updates): custom.css after the built-in styles, custom.js after
# every script. Text that would end its block early is refused, so a file can't change the page around it.
CUSTOM = {"custom.css": (b"</style",), "custom.js": (b"</script", b"<!--")}


def page_file(path, forbidden):
    """A file to add to the page, as UTF-8 bytes with LF line endings, or b"" (missing, not a regular file, too big,
    not UTF-8, or containing text that would end its block). Line endings matter: the browser turns CR LF into LF
    before checking the script's CSP hash, so the hash must be of the LF text."""
    try:   # opened without blocking, then checked: a FIFO (even one swapped in at the last moment) can't hang us
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with open(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("not a regular file")
            data = f.read(CUSTOM_MAX + 1)
        if len(data) > CUSTOM_MAX:
            raise ValueError(f"over {CUSTOM_MAX // 1024} KB")
        data.decode("utf-8")
        if b"\0" in data:
            raise ValueError("contains a NUL byte")
    except FileNotFoundError:
        return b""
    except (OSError, ValueError) as e:   # UnicodeDecodeError is a ValueError
        print(f"grovyd: ignoring {path}: {'not UTF-8' if isinstance(e, UnicodeDecodeError) else e}", file=sys.stderr,
              flush=True)
        return b""
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    bad = [t.decode() for t in forbidden if t in data.lower()]
    if bad:
        print(f"grovyd: ignoring {path}: contains {bad[0]}", file=sys.stderr, flush=True)
        return b""
    return data


EXT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
ext_lock = threading.Lock()


def extensions_off_path():
    return os.path.join(core.state_dir(), "extensions-off.json")


# Extensions that start off: they run only once switched on in ⚙ → Extensions (kept in extensions-on.json).
DEFAULT_OFF = frozenset({"idle"})


def default_off():
    """DEFAULT_OFF, except on a gateway: there Idle's page entry is only a shortcut to ⚙ → Machines (the stopping runs
    on each machine, switched there), so it is not hidden until someone finds the toggle."""
    return frozenset() if core.trunk_only() else DEFAULT_OFF


def extensions_on_path():
    return os.path.join(core.state_dir(), "extensions-on.json")


def _names(path):
    try:
        with open(path, encoding="utf-8") as f:
            names = json.load(f)
    except (OSError, ValueError):
        return set()
    if not isinstance(names, list):
        return set()
    return {n for n in names if isinstance(n, str) and EXT_NAME.fullmatch(n)}


def extensions_off():
    """The page extensions that are off in ⚙ → Extensions: one list for every device, kept in the state dir."""
    return sorted((_names(extensions_off_path()) | default_off()) - _names(extensions_on_path()))[:200]


def set_extension(name, on):
    """⚙ → Extensions: turn one on or off. It applies when a page next loads (an extension can't be undone live)."""
    if not isinstance(name, str) or not EXT_NAME.fullmatch(name):
        return 400, {"error": "bad extension name"}
    if not isinstance(on, bool):
        return 400, {"error": "on must be true or false"}
    with ext_lock:
        off, onn = _names(extensions_off_path()), _names(extensions_on_path())
        was = off.copy(), onn.copy()
        if on:
            off.discard(name)
            if name in default_off():   # only these need remembering as switched on (a gateway's on-by-default idle
                # isn't: it would switch the sweep on if this computer later runs sessions)
                onn.add(name)
        elif len(off) >= 200:
            return 400, {"error": "too many extensions turned off"}
        else:
            off.add(name)
            onn.discard(name)
        try:   # only what changed is written, so a failure can't leave the two files disagreeing
            if off != was[0]:
                core.atomic_write_json(extensions_off_path(), sorted(off))
            if onn != was[1]:
                core.atomic_write_json(extensions_on_path(), sorted(onn))
        except OSError as e:
            return 500, {"error": f"couldn't save it: {e}"}
    return 200, {"off": extensions_off()}


# Themes (⚙ → Theme): a CSS file added after grovy's own styles, before custom.css. Built-in ones are in themes/ in
# the grovy folder; the user's own in ~/.config/grovy/themes/, where one with the same name replaces a built-in. The
# choice is kept in the state dir, for every device; none (or a theme that is gone) means grovy's default look.
THEMES_DIR = os.path.join(core.HERE, "themes")
THEME_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
theme_lock = threading.Lock()   # atomic_write_json's temp file is per process, not per thread


def theme_dirs():
    return [os.path.join(core.config_dir(), "themes"), THEMES_DIR]   # the user's first: theirs wins


def themes():
    """The names of the themes there are, sorted."""
    names = set()
    for d in theme_dirs():
        try:
            names.update(f[:-4] for f in os.listdir(d) if f.endswith(".css") and THEME_NAME.fullmatch(f[:-4]))
        except OSError:
            pass
    return sorted(names)[:100]


def theme_files():
    """Every theme folder and the files in them, for the page's reload check (a theme added, edited or removed)."""
    out = []
    for d in theme_dirs():
        out.append(d)
        try:
            out += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith(".css")][:100]
        except OSError:
            pass
    return out


def theme_css(name):
    """The CSS of theme `name`: the user's file if there is a usable one, else the built-in, else b"" (see
    page_file; a user's file that is refused, or a dangling link, falls back to the built-in of that name)."""
    if not name or not THEME_NAME.fullmatch(name):
        return b""
    for d in theme_dirs():
        path = os.path.join(d, name + ".css")
        if os.path.lexists(path):
            css = page_file(path, CUSTOM["custom.css"])
            if css or (os.path.isfile(path) and os.path.getsize(path) == 0):   # an empty file blanks the theme on purpose
                return css
    return b""


def theme_path():
    return os.path.join(core.state_dir(), "theme.json")


def current_theme():
    try:
        with open(theme_path(), encoding="utf-8") as f:
            name = json.load(f).get("theme")
    except (OSError, ValueError, AttributeError):
        return None
    return name if isinstance(name, str) and THEME_NAME.fullmatch(name) else None


def set_theme(name):
    """⚙ → Theme: name, or None for grovy's default look. It applies when a page next loads."""
    if name is not None and (not isinstance(name, str) or name not in themes()):
        return 400, {"error": "no such theme"}
    try:
        with theme_lock:
            core.atomic_write_json(theme_path(), {"theme": name})
    except OSError as e:
        return 500, {"error": f"couldn't save it: {e}"}
    return 200, {"theme": name}
