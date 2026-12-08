"""`grovy help TOPIC`: what Claude sessions read on demand instead of a long guide at every start (docs/commands.md,
"Surfaces"). The SessionStart hint (claude.session_hint) only names grovy's widget types and nouns; a command's own doc
and schema are `grovy help NOUN.VERB`; what isn't a command (writing replies for the phone, live cards from scripts,
how to make a page, reviewing a document) is a topic here. Plain text, read by the CLI with no daemon needed.

Describe, don't prescribe: what grovy can do and how, not when Claude must use it.
"""
import os
import re

from . import core


def _python_path():
    """Sessions get grovy's folder on PYTHONPATH; one started before that needs it spelled out."""
    if core.HERE in os.environ.get("PYTHONPATH", "").split(os.pathsep):
        return "it is on PYTHONPATH in grovy sessions"
    return f"first `import sys; sys.path.insert(0, {core.HERE!r})`"


def widget_intro():
    return """\
Replies on the phone. The user may read your final message of each turn on a phone, which renders Markdown, LaTeX math
($..$ inline, $$..$$ on lines of their own) and ```widget blocks: one JSON object each, drawn by grovy (no HTML). The
terminal shows the raw JSON, so the key facts belong in the text too. A widget is worth it when it beats text; one per
reply is usually plenty. choices and form only fill the user's message box: they review it and send it. A block that
doesn't match its type's schema is shown on the phone as "Widget not shown" with the reason.
Images and files come from a command that prints the block to paste: `grovy image FILE [--caption T]`,
`grovy share new FILE [--caption T]`. Scripts can show widgets live as they run: `grovy help live`.
"""


def live():
    return f"""\
Live cards: a script you run (training, a build, a long test run, a batch job) can show cards on the phone while it
runs, updated in place. Meant for scripts you write to run, not the user's code unless they ask.

Python: `import grovy` ({_python_path()}; outside grovy's sessions every call does nothing):
  for x in grovy.track(xs, "Title"): ...          a progress bar, like tqdm
  p = grovy.progress("Title", total=N); p.set(n, note=".."); p.advance()
  grovy.note("markdown", tone="ok|warn|bad")      a note in the chat now
  lg = grovy.log("Title"); print(..., file=lg)    the last lines of some output
  w = grovy.show(widget_dict); w.update(d); w.done()   any widget type (grovy help widget)
Shell:
  cmd | grovy tail --title T                        (copies its input through unchanged)
  grovy progress KEY N --max M [--done | --failed MSG]
  grovy note TEXT
  grovy show JSON --key K                           later calls with the same key update it
They never fail the caller: problems go to stderr.
"""


def page():
    return """\
Pages: for something bigger than a widget (a report, a dashboard, an interactive explorer), or when the user asks for
a page ("local page" means this). Write one self-contained HTML file: phone-first, light and dark; inline JS and CSS,
libraries pinned from cdnjs, jsdelivr or unpkg, Google Fonts, data: images. The page has no network, storage or
cookies, so embed the data. `grovy.send(text)` in it fills the user's message box (they send it).
Publish it with `grovy page publish FILE --title T`, as a command of its own (not chained with others); the same file
name makes a new version. `grovy page ls`, `grovy page rm NAME`. Mention it in your reply. Only the user can share a page.
"""


def doc():
    return """\
Document notes: the phone shows a session's Markdown and LaTeX files (NAME.md, NAME.tex) with notes beside the text,
kept in NAME.notes.json next to the file (plain JSON: read it to see the user's notes and replies).
When the user asks you to comment on, review or leave notes in such a file, they write it, so leave the file as it
is and add each note with
  grovy doc comment new self PATH "the note" --quote "the passage it is about"
(PATH relative to the session's folder; `grovy doc reply new self PATH ID "text"` answers one). Quote the passage as it
reads: a .tex file is shown as its source, so quote it verbatim; Markdown is rendered, so quote the rendered text,
without the Markdown punctuation. `grovy help doc.comment.new` for the rest.
"""


TOPICS = {"widget": widget_intro, "live": live, "page": page, "doc": doc}
ABOUT = {"widget": "replies on the phone: Markdown, LaTeX, ```widget blocks (grovy help widget TYPE)",
         "live": "cards a running script shows and updates (Python `import grovy`, shell)",
         "page": "publishing an HTML page for the phone",
         "doc": "notes on the user's Markdown and LaTeX documents"}


COMMAND = re.compile(r"(?<![\w.])grovy (?=[a-z])")   # `grovy page ls`, not `grovy.track` or `import grovy`


def _runnable(text):
    """The command as this session runs it: its full path when `grovy` on PATH isn't this grovy."""
    from . import claude
    g = claude.grovy_word()
    return text if g == "grovy" else COMMAND.sub(lambda m: g + " ", text)


def text(name):
    fn = TOPICS.get(name)
    return _runnable(fn()) if fn else None


def footer():
    return _runnable("Topics: " + ", ".join(f"grovy help {t}" for t in TOPICS) + ".")

