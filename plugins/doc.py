"""grovy's built-in document-notes plugin: comments and notes on a Markdown or LaTeX file a session works in, for
extensions/doc.js (⋯ → Document notes). You write the document yourself; grovy never changes it. The notes live in a
sidecar JSON file next to the document, so they are plain text and editable in any editor — and the session's Claude
can read them with its ordinary file tools and add its own with `grovy x doc note`.

Markdown (`.md`, `.markdown`) and LaTeX (`.tex`, `.latex`) files are both listed and annotated — a folder of `.tex`
files synced with Overleaf (extensions/overleaf.js) is reviewed here the same way a single `.md` is.

A document `plan.md` keeps its notes in `plan.notes.json` beside it:

    {"doc": "plan.md",
     "comments": [
       {"id": "7f3a1c", "author": "you"|"claude", "quote": "exact passage selected from the document",
        "prefix": "a little of the text just before the quote (disambiguates a repeated passage; may be empty)",
        "body": "the note (Markdown)", "created": 1764000000,
        "replies": [{"author": "claude", "body": "..", "created": 1764000100}]}]}

A note is anchored to the quoted passage, not a line number, so it survives edits to the Markdown; a passage that no
longer appears in the document is shown as "unanchored" rather than moved to the wrong place. Notes are ephemeral:
there is no "resolved" state — you clear a note (addressed, or not wanted) and it's gone. The sidecar is kept out of
`git status` (added to the repo's local, never-committed `.git/info/exclude`) the first time grovy writes one.

Routes (behind grovy's login, called with grovy.api() from the page):
    GET  /api/x/doc/list?session=S                    -> the documents under the session's folder, with note counts
    GET  /api/x/doc/read?session=S&path=P             -> one document's text, a content hash, whether it's editable, notes
    POST /api/x/doc/comment {session, path, quote, prefix, body}  -> add a note (author "you")
    POST /api/x/doc/reply   {session, path, id, body}             -> reply to a note (author "you")
    POST /api/x/doc/remove  {session, path, id}                   -> delete a note
    POST /api/x/doc/write   {session, path, text, base_sha?}      -> overwrite an editable (.tex) document's text

Command (run by the session's Claude, so it can add notes without hand-editing JSON):
    grovy x doc note FILE --body TEXT [--quote TEXT] [--prefix TEXT]   -> add a note (author "claude")

The document itself is read-only except for `.tex`/`.latex` files (a folder of LaTeX notes, e.g. an Overleaf project):
those can be edited in the pane and saved with `write`, which is the only route that ever changes the document. The
write is optimistic-concurrency guarded: the page sends the hash of the text it started from, and a save is refused
(409) when the file changed underneath it (Claude or an Overleaf pull touched it), so an edit can't silently clobber
another. Markdown is still never written by grovy — you write it in your own editor.

Safety (docs/DESIGN.md, "Document notes", has the reasons): files are only ever read from, and the sidecar (and an
editable document on an explicit save) only ever written to, inside the folder the session works in (routes) or the
folder Claude ran the command in — never a path escaping it. A path is a relative, `..`-free name ending in a document
extension; it is joined to that folder and must
resolve with no symlink component, so a link can't redirect the read or write outside the tree (the same gate
extensions/git.js's file view uses). Reads use O_NOFOLLOW and the sidecar is written atomically (a temp file, then
rename), replacing any symlink left in its place. A plugin of your own named doc.py (~/.config/grovy/plugins/)
replaces this one.
"""
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import threading
import time

DOC_EXT = (".md", ".markdown", ".tex", ".latex")   # files that can be annotated: Markdown and LaTeX
EDIT_EXT = (".tex", ".latex")                       # files that can also be edited and saved in the pane (LaTeX source)
NOTES_SUFFIX = ".notes.json"
EXCLUDE_PATTERN = "*.notes.json"
FILES_MAX = 500              # Markdown files listed for one folder
WALK_ENTRIES_MAX = 20000     # directory entries scanned before the walk gives up (a huge tree)
DOC_MAX = 512 * 1024         # bytes of a document sent to the page
NOTES_MAX = 4 * 1024 * 1024  # bytes of a sidecar read
COMMENTS_MAX = 2000          # notes kept in one sidecar
REPLIES_MAX = 200            # replies kept on one note
QUOTE_MAX = 4000             # characters of an anchored passage
PREFIX_MAX = 120             # characters of disambiguating text before the passage
BODY_MAX = 16 * 1024         # characters of one note or reply
GIT_TIMEOUT = 5              # seconds for the one `git rev-parse` used to find the exclude file
ID_RE = re.compile(r"[0-9a-f]{6,32}")
SKIP_DIRS = {".git", "node_modules", ".hg", ".svn", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache",
             ".pytest_cache", "dist", "build", ".next", ".cache"}

# Writes serialize: two taps from the page (or a reply racing a delete) each do read-modify-write on the sidecar, so
# without this the second could drop the first's change. Claude editing the file between turns is outside this and is
# a documented limitation (DESIGN.md): the window is one request wide.
WRITE_LOCK = threading.Lock()


class DocError(Exception):
    status = 502


class NotFound(DocError):
    status = 404


class BadRequest(DocError):
    status = 400


class Conflict(DocError):
    status = 409


class Denied(DocError):
    status = 403


WHO = threading.local()   # .user: whether the route or command running on this thread is the user's (the phone)
PROTECTED = [None]        # grovy.protected, set by setup()


def guard(full):
    """grovy's own settings or state (GROVY_HOME kept in a session's folder: peers.json's tokens, the login token) are
    the user's alone: no one else reads or writes them through a session's folder. Denied."""
    check = PROTECTED[0]
    if check is not None and not getattr(WHO, "user", True) and check(full):
        raise Denied("that file is in grovy's own folders: only you can read or change it")


class Unknown(LookupError):
    """No hook has said where the session works yet."""


def is_doc(name):
    return name.lower().endswith(DOC_EXT)


def is_editable(name):
    return name.lower().endswith(EDIT_EXT)


def content_sha(text):
    """A short content fingerprint of a document's text, so a save can tell whether the file changed underneath it."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def notes_path_of(docrel):
    """The sidecar path for a document path: plan.md -> plan.notes.json (plan.tex -> plan.notes.json)."""
    for ext in DOC_EXT:
        if docrel.lower().endswith(ext):
            return docrel[: -len(ext)] + NOTES_SUFFIX
    return docrel + NOTES_SUFFIX


def safe_rel(path):
    """A path from the request made safe to join to the working folder: a non-empty relative name with no `..`
    segment and no control character (a NUL makes os functions raise; newlines don't belong in a name)."""
    if not isinstance(path, str) or not path or path.startswith("/"):
        raise BadRequest("bad path")
    if ".." in path.split("/") or any(c < " " for c in path):
        raise BadRequest("bad path")
    return path


def resolve_in(base, rel):
    """Join rel (already `safe_rel`) to base and require no symlink component: realpath(full) == full means no part
    of the path is a link, and (since full is base + rel) that it stays inside base. Returns the absolute path."""
    base_real = os.path.realpath(base)
    full = os.path.join(base_real, rel)
    if os.path.realpath(full) != full:
        raise NotFound("no such file here")
    guard(full)
    return full


def read_file(full, limit):
    """Read a regular file at an already-resolved path, never following a final symlink, up to `limit`+1 bytes.
    Returns (bytes, cut) or raises NotFound (missing, a link, a directory, not a regular file)."""
    try:
        fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise NotFound("no such file here")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotFound("not a regular file")
        chunks, remaining = [], limit + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError as e:
        raise DocError(f"can't read the file: {e}")
    finally:
        os.close(fd)
    data = b"".join(chunks)
    return data[:limit], len(data) > limit


def doc_rel(path):
    """A document path from the request: `safe_rel`, and a Markdown or LaTeX name."""
    rel = safe_rel(path)
    if not is_doc(rel):
        raise BadRequest("not a Markdown or LaTeX file (.md, .markdown, .tex, .latex)")
    return rel


def load_notes(base, docrel):
    """The sidecar's parsed contents (a dict with a `comments` list), (None, error message) if it won't parse, or
    (None, None) if there is none. Never raises for a bad sidecar: the page shows the error so it can be fixed."""
    sidecar = notes_path_of(docrel)
    try:
        full = resolve_in(base, sidecar)
    except NotFound:
        return None, "the notes file is a symlink or its folder changed"
    if not os.path.lexists(full):
        return None, None
    try:
        data, cut = read_file(full, NOTES_MAX)
    except NotFound:
        return None, None
    except DocError as e:
        return None, str(e)
    if cut:
        return None, f"the notes file is larger than {NOTES_MAX // 1024} KB"
    try:
        obj = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        return None, f"the notes file isn't valid JSON ({e})"
    if not isinstance(obj, dict) or not isinstance(obj.get("comments"), list):
        return None, "the notes file isn't in the expected shape (a JSON object with a \"comments\" list)"
    return obj, None


def author_of(a):
    return "claude" if a == "claude" else "you"


def num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else 0


def clean_comment(c):
    """One stored comment, as the page should see it: tolerant of hand-edited or Claude-written entries. Returns
    None for something that isn't a usable note (no id or no body)."""
    if not isinstance(c, dict):
        return None
    cid = c.get("id")
    if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
        return None
    body = c.get("body")
    if not isinstance(body, str) or not body.strip():
        return None
    replies = []
    raw_replies = c.get("replies")   # a hand-edited sidecar may put anything here; a non-list is simply ignored
    for r in (raw_replies if isinstance(raw_replies, list) else [])[:REPLIES_MAX]:
        if isinstance(r, dict) and isinstance(r.get("body"), str) and r["body"].strip():
            replies.append({"author": author_of(r.get("author")), "body": r["body"][:BODY_MAX],
                            "created": num(r.get("created"))})
    return {"id": cid, "author": author_of(c.get("author")),
            "quote": c.get("quote")[:QUOTE_MAX] if isinstance(c.get("quote"), str) else "",
            "prefix": c.get("prefix")[:PREFIX_MAX] if isinstance(c.get("prefix"), str) else "",
            "body": body[:BODY_MAX], "created": num(c.get("created")), "replies": replies}


def comments_list(obj):
    """The usable comments from a loaded sidecar (or [] for none), each cleaned for the page."""
    if not obj:
        return []
    return [c for c in (clean_comment(x) for x in obj.get("comments", [])) if c][:COMMENTS_MAX]


def note_count(base, docrel):
    """How many usable notes a document has (0 if it has no sidecar). Only annotated files are parsed."""
    if not os.path.exists(os.path.join(os.path.realpath(base), notes_path_of(docrel))):
        return 0
    obj, _ = load_notes(base, docrel)
    return len(comments_list(obj))


def make_comment(author, quote, prefix, body):
    """A fresh note. `body` is already validated non-empty; quote/prefix are optional anchors."""
    return {"id": secrets.token_hex(6), "author": author_of(author), "quote": (quote or "")[:QUOTE_MAX],
            "prefix": (prefix or "")[:PREFIX_MAX], "body": body, "created": int(time.time()), "replies": []}


def git_exclude_path(folder):
    """The repo's local exclude file for `folder` (handles worktrees via `git rev-parse --git-path`), or None if it
    isn't a git repo / git isn't available. `--git-path` runs no repo-configured program (no pager, hook or filter)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", LC_ALL="C")
    try:
        p = subprocess.run(["git", "-C", folder, "rev-parse", "--git-path", "info/exclude"],
                           capture_output=True, text=True, env=env, timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    out = p.stdout.strip()
    if p.returncode != 0 or not out:
        return None
    return out if os.path.isabs(out) else os.path.join(folder, out)


def ensure_excluded(folder):
    """Best-effort: keep the sidecar out of `git status` by adding `*.notes.json` to the repo's local, never-committed
    exclude file. Never raises (a failure just means the file shows in git status). Called once, off the write lock,
    when a new sidecar is created under `folder`.

    `git rev-parse --git-path` computes the path lexically from (untrusted) git metadata, so a hostile repo could point
    it at a symlink (`.git/info/exclude -> ~/.bashrc`) or a FIFO. We therefore open with O_NOFOLLOW (a symlinked
    exclude file is refused, not followed), never create directories (a missing `info/` just means we skip, never a
    write at a redirected path), and confirm a regular file on the fd — so this can only ever append to a real exclude
    file that already sits where git put it."""
    try:
        path = git_exclude_path(folder)
        if not path:
            return
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)
        except OSError:
            return   # a symlink at the final component (ELOOP), a missing info/ directory (ENOENT), a permission error
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return
            existing = b""
            while len(existing) <= 1_000_000:   # an enormous exclude file: leave it well alone
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                existing += chunk
            else:
                return
            if EXCLUDE_PATTERN in existing.decode("utf-8", "replace").splitlines():
                return
            lead = b"" if (not existing or existing.endswith(b"\n")) else b"\n"
            os.write(fd, lead + f"# grovy document notes (ephemeral; delete this line to track them)\n"
                     f"{EXCLUDE_PATTERN}\n".encode("utf-8"))
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    except OSError:
        pass


def sidecar_exists(base, docrel):
    """Whether a document already has a sidecar (so a write to it isn't a first creation)."""
    return os.path.exists(os.path.join(os.path.realpath(base), notes_path_of(docrel)))


def atomic_write(cwd, rel, data, what="file"):
    """Write `data` (bytes) to `rel` inside `cwd`, atomically and without following a symlink. `rel` is already a safe
    relative path; its parent must contain no symlink component (so the write stays in the tree), and the final write
    is a temp file in the same directory followed by a rename (which replaces any symlink left at the name)."""
    base_real = os.path.realpath(cwd)
    full = os.path.join(base_real, rel)
    parent = os.path.dirname(full)
    if os.path.realpath(parent) != parent:   # a symlinked folder would place the write outside the tree
        raise NotFound(f"can't write the {what} here")
    guard(full)
    tmp = full + f".tmp.{secrets.token_hex(6)}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, full)
    except OSError as e:
        try:   # a failed open, write or rename must not leave the temp file behind
            os.unlink(tmp)
        except OSError:
            pass
        raise DocError(f"can't write the {what}: {e}")


def setup(grovy):
    PROTECTED[0] = getattr(grovy, "protected", None)   # (a test's stand-in API may lack it)

    def working_dir(session):
        """The folder the session last reported working in, or raise. Mirrors extensions/git.js's gate."""
        if not isinstance(session, str):
            raise LookupError
        d = grovy.session(session)
        if not d:
            raise LookupError
        cwd = (d.get("session") or {}).get("cwd")
        if not cwd:
            raise Unknown
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise NotFound("the session's folder is gone")
        return cwd

    def answer(fn):
        def run(request):
            args = request.body if request.method == "POST" else request.query
            # a route is the phone's (behind the login); a command says who calls
            WHO.user = getattr(getattr(request, "caller", None), "is_user", True)
            if not isinstance(args, dict):
                return 400, {"error": "expected a JSON object"}
            try:
                try:
                    cwd = working_dir(args.get("session"))
                except Unknown:
                    return {"dir": None}
                except LookupError:
                    return 404, {"error": "no such session"}
                return dict(fn(cwd, args), dir=cwd)
            except DocError as e:
                return e.status, {"error": f"doc: {e}"}
        return run

    @grovy.route("GET", "list")
    @answer
    def list_docs(cwd, args):
        base_real = os.path.realpath(cwd)
        found, scanned, cut = [], 0, False
        for root, dirs, files in os.walk(base_real, followlinks=False):
            if not getattr(WHO, "user", True) and PROTECTED[0] and PROTECTED[0](root):   # grovy's own: not listed for others
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
            scanned += len(dirs)
            for f in files:
                scanned += 1
                if len(found) > FILES_MAX or scanned > WALK_ENTRIES_MAX:
                    cut = True   # stop here, before statting every file in one huge directory
                    break
                if is_doc(f) and not f.startswith("."):
                    rel = os.path.relpath(os.path.join(root, f), base_real)
                    found.append({"path": rel, "count": note_count(base_real, rel)})
            if cut:
                break
        found.sort(key=lambda e: e["path"].lower())
        return {"files": found[:FILES_MAX], "truncated": cut or len(found) > FILES_MAX}

    @grovy.route("GET", "read")
    @answer
    def read_doc(cwd, args):
        rel = doc_rel(args.get("path"))
        full = resolve_in(cwd, rel)
        data, cut = read_file(full, DOC_MAX)
        if b"\0" in data:
            raise BadRequest("that file isn't text")
        text = data.decode("utf-8", "replace")
        if cut:
            text = text.rstrip("�")
        obj, err = load_notes(cwd, rel)
        # Editable only when it's a .tex/.latex file, we have all of it (saving a truncated document would drop the
        # unseen tail), and it is valid UTF-8 (the editor is UTF-8, so saving a latin-1/binary file back would replace
        # its bytes with U+FFFD and lose data). `sha` is the fingerprint the page echoes back on save (see `write`).
        editable = is_editable(rel) and not cut
        if editable:
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                editable = False
        return {"path": rel, "text": text, "truncated": cut, "comments": comments_list(obj), "notes_error": err,
                "editable": editable, "sha": content_sha(text)}

    @grovy.route("POST", "write")
    @answer
    def write_doc(cwd, args):
        """Overwrite an editable document (.tex/.latex) with new text. The only route that changes the document.
        Guarded: `base_sha` is the hash the page read; if the file changed underneath (Claude, an Overleaf pull), the
        save is refused (409) rather than clobbering it. Markdown is never written here."""
        rel = doc_rel(args.get("path"))
        if not is_editable(rel):
            raise BadRequest("only LaTeX (.tex/.latex) documents can be edited here")
        text = args.get("text")
        if not isinstance(text, str):
            raise BadRequest("the document text is required")
        if "\0" in text:
            raise BadRequest("the document text can't contain a NUL byte")
        data = text.encode("utf-8")
        if len(data) > DOC_MAX:
            raise BadRequest(f"the document is larger than {DOC_MAX // 1024} KB")
        base_sha = args.get("base_sha") if isinstance(args.get("base_sha"), str) else None
        with WRITE_LOCK:
            full = resolve_in(cwd, rel)   # must exist and sit safely inside the folder (no symlink component)
            if not os.path.exists(full):
                raise NotFound(f"no such document: {rel[:100]}")
            cur, cut = read_file(full, DOC_MAX)
            if b"\0" in cur:
                raise BadRequest("that file isn't text")
            current = cur.decode("utf-8", "replace")
            if cut:
                current = current.rstrip("�")
            if base_sha and content_sha(current) != base_sha:
                raise Conflict("the file changed on disk since you opened it — re-read it before saving")
            atomic_write(cwd, rel, data, what="document")
        grovy.invalidate("doc")
        return {"path": rel, "text": text, "sha": content_sha(text), "editable": True, "truncated": False}

    def write_notes(cwd, rel, obj):
        data = json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")
        if len(data) > NOTES_MAX:
            raise BadRequest(f"the notes would be larger than {NOTES_MAX // 1024} KB")
        atomic_write(cwd, notes_path_of(rel), data, what="notes")

    def mutate(cwd, rel, change):
        """Read-modify-write the sidecar under WRITE_LOCK: load it (fresh, so a concurrent change isn't lost),
        hand `change` the comments list to edit, and write it back atomically. `change` returns a value to pass on."""
        full = resolve_in(cwd, rel)   # the document itself must exist and sit safely inside the folder
        if not os.path.exists(full):
            raise NotFound(f"no such document: {rel[:100]}")
        with WRITE_LOCK:
            obj, err = load_notes(cwd, rel)
            if err:
                raise BadRequest(err + " — fix or remove it before adding notes")
            obj = obj or {"doc": os.path.basename(rel), "comments": []}
            obj.setdefault("comments", [])
            if not isinstance(obj["comments"], list):
                raise BadRequest("the notes file's \"comments\" isn't a list")
            out = change(obj["comments"])
            write_notes(cwd, rel, obj)
        grovy.invalidate("doc")   # whoever wrote (a route, a command, grovy x doc note): watches recompute
        return out

    def append(comments, author, quote, prefix, body):
        if len(comments) >= COMMENTS_MAX:
            raise BadRequest(f"this document already has {COMMENTS_MAX} notes")
        c = make_comment(author, quote, prefix, body)
        comments.append(c)
        return c

    def find(comments, cid):
        if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
            raise BadRequest("bad note id")
        for c in comments:
            if isinstance(c, dict) and c.get("id") == cid:
                return c
        raise NotFound("no such note")

    def text_arg(args, key, limit, what):
        v = args.get(key)
        if not isinstance(v, str) or not v.strip():
            raise BadRequest(f"{what} is required")
        if len(v) > limit:
            raise BadRequest(f"{what} is too long (over {limit} characters)")
        return v

    def comment_by(cwd, args, author):
        rel = doc_rel(args.get("path"))
        quote = args.get("quote") if isinstance(args.get("quote"), str) else ""
        prefix = args.get("prefix") if isinstance(args.get("prefix"), str) else ""
        body = text_arg(args, "body", BODY_MAX, "the note")
        fresh = not sidecar_exists(cwd, rel)
        out = mutate(cwd, rel, lambda cs: append(cs, author, quote, prefix, body))
        if fresh:
            ensure_excluded(cwd)   # off the write lock: it shells out to git
        return {"comment": clean_comment(out)}

    grovy.route("POST", "comment", answer(lambda cwd, args: comment_by(cwd, args, "you")))

    def reply_by(cwd, args, author):
        rel = doc_rel(args.get("path"))
        body = text_arg(args, "body", BODY_MAX, "the reply")

        def change(comments):
            c = find(comments, args.get("id"))
            replies = c.setdefault("replies", [])
            if not isinstance(replies, list):
                raise BadRequest("that note's replies aren't a list")
            if len(replies) >= REPLIES_MAX:
                raise BadRequest(f"that note already has {REPLIES_MAX} replies")
            replies.append({"author": author, "body": body, "created": int(time.time())})
            return c
        return {"comment": clean_comment(mutate(cwd, rel, change))}

    grovy.route("POST", "reply", answer(lambda cwd, args: reply_by(cwd, args, "you")))

    @grovy.route("POST", "remove")
    @answer
    def remove_comment(cwd, args):
        rel = doc_rel(args.get("path"))

        def change(comments):
            comments.remove(find(comments, args.get("id")))
            return True
        mutate(cwd, rel, change)
        return {"ok": True}

    USAGE = "usage: grovy x doc note FILE --body TEXT [--quote TEXT] [--prefix TEXT]"

    @grovy.command
    def doc_command(cmd):
        """`grovy x doc note ...`, for the session's Claude to add a note without hand-editing JSON (author "claude").
        Resolves FILE against the folder the command ran in, with the same path safety as the routes."""
        args = cmd.args
        if not args or args[0] != "note":
            return 2, USAGE
        opts, positional, rest, i = {"body": None, "quote": "", "prefix": ""}, [], args[1:], 0
        while i < len(rest):
            a = rest[i]
            if a in ("--body", "--quote", "--prefix"):
                if i + 1 >= len(rest):
                    return 2, f"{a} needs a value\n{USAGE}"
                opts[a[2:]], i = rest[i + 1], i + 2
            elif a.startswith("--"):
                return 2, f"unknown option {a}\n{USAGE}"
            else:
                positional.append(a)
                i += 1
        if len(positional) != 1:
            return 2, f"give exactly one FILE to annotate\n{USAGE}"
        if not opts["body"] or not opts["body"].strip():
            return 2, f"--body is required (the note text)\n{USAGE}"
        if len(opts["body"]) > BODY_MAX:
            return 2, f"the note is too long (over {BODY_MAX} characters)"
        base = cmd.cwd
        if not base or not os.path.isdir(base):
            return 2, "couldn't tell which folder this ran in"
        want = os.path.relpath(positional[0], base) if os.path.isabs(positional[0]) else positional[0]
        # what doc.comment.new does: its grants decide (on the calling session; by name outside one)
        cmd.check("comment.new", {"session": cmd.session, "path": want, "body": opts["body"], "quote": opts["quote"],
                                  "prefix": opts["prefix"]} if cmd.session else None)
        try:
            rel = doc_rel(want)
            fresh = not sidecar_exists(base, rel)
            c = mutate(base, rel, lambda cs: append(cs, "claude", opts["quote"], opts["prefix"], opts["body"]))
        except NotFound as e:
            return 1, f"doc: {e} (the file must be a Markdown or LaTeX file in this folder)"
        except DocError as e:
            return 1, f"doc: {e}"
        if fresh:
            ensure_excluded(base)
        n = note_count(base, rel)
        return (f"Added a note to {rel} (id {c['id']}; {n} note{'s' if n != 1 else ''} now). "
                f"The user reads and replies to it in grovy under ⋯ → Document notes.")

    # ---- The same, as commands (docs/commands.md): `grovy doc list t1`, grovy.call("doc.get", {session, path}).
    # Each runs the route's own function (a command's call has .query and .body = its arguments). A note or reply is
    # yours when you add it (the phone), Claude's when anyone else does (a session). Overwriting the document and
    # removing a note are yours alone. Reads depend on "doc", which every write invalidates (routes, commands and
    # `grovy x doc note` alike), and on "session:SESSION" (Claude may have edited a file: a turn ended), recomputed
    # at most every 2 s.
    def doc_args(props=None, required=("session",)):
        return {"type": "object", "required": list(required), "properties": dict(
            {"session": {"$ref": "grovy:session", "description": "the session whose folder the document is in"}},
            **(props or {}))}

    path_ = {"type": "string", "maxLength": 4096, "description": "the document, relative to the session's folder"}
    note_id = {"type": "string", "maxLength": 32, "description": "the note's id"}
    reads = dict(read=True, depends=["doc", "session:{session}"], caller_independent=True, every=2)

    def as_caller(fn):   # the author is who calls: you on the phone, Claude anywhere else
        return lambda call: answer(lambda cwd, args: fn(cwd, args, "you" if call.caller.is_user else "claude"))(call)

    grovy.define("list", list_docs, doc_args(), **reads,
                 doc="The Markdown and LaTeX documents under the session's folder, with how many notes each has.")
    grovy.define("get", read_doc, doc_args({"path": path_}, ("session", "path")), **reads,
                 doc="A document's text (capped), its hash (sha, for doc.set's base_sha), whether it can be edited "
                     "here (LaTeX), and its notes.")
    grovy.define("set", write_doc, doc_args({
        "path": path_, "text": {"type": "string", "maxLength": DOC_MAX, "description": "the whole new text"},
        "base_sha": {"type": "string", "maxLength": 128, "description": "the sha doc.get gave: refused if the file "
                     "changed since"}}, ("session", "path", "text")), user_only=True,
        doc="Overwrite an editable (.tex/.latex) document with your text, only if it hasn't changed since you read it. "
            "Yours alone.")
    grovy.define("comment.new", as_caller(comment_by), doc_args({
        "path": path_,
        "quote": {"type": "string", "maxLength": DOC_MAX, "default": "",
                  "description": f"the passage it is about (kept up to {QUOTE_MAX} characters)"},
        "prefix": {"type": "string", "maxLength": DOC_MAX, "default": "",
                   "description": "a little of the text just before the passage (tells a repeated one apart)"},
        "body": {"type": "string", "maxLength": BODY_MAX, "description": "the note (Markdown)"}},
        ("session", "path", "body")),
        doc="Add a note to a document, anchored to a quoted passage (yours from the phone, Claude's otherwise).")
    grovy.define("reply.new", as_caller(reply_by), doc_args({
        "path": path_, "id": note_id, "body": {"type": "string", "maxLength": BODY_MAX, "description": "the reply"}},
        ("session", "path", "id", "body")),
        doc="Reply to a note (yours from the phone, Claude's otherwise).")
    grovy.define("comment.remove", remove_comment, doc_args({"path": path_, "id": note_id},
                                                                    ("session", "path", "id")),
                 user_only=True, destructive=True, doc="Clear a note (addressed, or not wanted). Yours alone.")
