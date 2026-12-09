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
`grovy x share FILE [--caption T]`. Scripts can show widgets live as they run: `grovy help live`.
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


# twig's built-ins as a person calls them (`grovy help twig`); every name in twig.ARITY has a line (a test checks)
TWIG_BUILTINS = (
    ("lists", ["map(xs, f)", "filter(xs, f)", "reduce(xs, init, (acc, x) => ..)", "sort_by(xs, f)", "sort(xs)",
               "reverse(xs)", "take(xs, n)", "drop(xs, n)", "zip(a, b)", "flat_map(xs, f)", "any(xs, f)",
               "all(xs, f)", "count(xs, f?)", "sum(xs)", "min(xs)", "max(xs)", "group_by(xs, f)", "unique(xs)",
               "range(n | a, b)", "len(x)"]),
    ("records", ["keys(r)", "values(r)", "entries(r)", "merge(a, b)", "pick(r, [k..])", "omit(r, [k..])",
                 "has(r, k)"]),
    ("text", ["lower(s)", "upper(s)", "trim(s)", "split(s, sep)", "join(xs, sep)", "contains(s|xs, x)",
              "starts_with(s, p)", "ends_with(s, p)", "replace(s, old, new)", "matches(s, regex)", 'glob(s, "*.py")', "str(x)"]),
    ("numbers", ["round(x)", "floor(x)", "ceil(x)", "abs(x)", "clamp(x, lo, hi)", 'bytes("1.5M")', 'duration("1h30m")']),
    ("functions", ["bind(f, args..)", "x |> f"]),
)


def _packed(label, entries, width=116):
    lines, cur = [], f"  {label:<10}"
    for e in entries:
        if len(cur) + len(e) + 2 > width and cur.strip() != label:
            lines.append(cur.rstrip())
            cur = " " * 12
        cur += e + "  "
    return "\n".join(lines + [cur.rstrip()])


def twig():
    return """\
twig: grovy's small pure language, for --where, --sort_by, watch maps and filters, rules, and the REPL (`grovy twig`
with no expression). Try one: grovy twig '[1, 2, 3].map(_ * 2)', or grovy twig '_.size > 10' --input '{"size": 20}'.
  values    1  2.5  "text"  'text'  true false null  [1, 2]  {name: "a", size: 3}
  fields    r.name  r["a b"]  xs.0  xs[i]  r?.maybe.missing  r.f ?? default
  functions x => x + 1   (a, b) => a + b   _.size > 10  (_ is the value a filter, map or watch is given)
  more      let x = 1; x + 1   c ? a : b   x |> f   match v { ok(x) => x, err(e) => e.message, _ => 0 }   v is err
  calls     len(xs) or xs.len(): a built-in's first argument can go before it
Built-ins:
""" + "\n".join(_packed(k, v) for k, v in TWIG_BUILTINS) + """
Names the frontend provides (the REPL, grovy twig EXPR): now (seconds since 1970; twig itself has no clock),
$1, $2.. (earlier results) and let bindings. Errors are values (match, is, ??): 1/0 is an err, never a crash.
"""


def watch():
    return """\
grovy watch NOUN VERB [args]: a read command's result, printed again each time it changes (the first at once), as
grovy NOUN VERB prints it; --json: one JSON line per change ({"version", "result"}). grovy watch --handle ID follows
a handle ({"$watch": ..} from a result, a stream or a promise).
  --count N        stop after N        --min S    at most one every S seconds     --timeout S   stop after S seconds
  --map TWIG       what to show of it, computed in grovyd (--filter TWIG: only changes passing it)
  --every 5m       the time, every 5 minutes     --spec JSON   a watch spec ({"zip": [..]}, ...)
  --machine pc     another machine's command
In the REPL (grovy twig): watch [--count N] [--min S] COMMAND [| twig].
"""


TOPICS = {"widget": widget_intro, "live": live, "page": page, "doc": doc, "twig": twig, "watch": watch}
ABOUT = {"widget": "replies on the phone: Markdown, LaTeX, ```widget blocks (grovy help widget TYPE)",
         "live": "cards a running script shows and updates (Python `import grovy`, shell)",
         "page": "publishing an HTML page for the phone",
         "doc": "notes on the user's Markdown and LaTeX documents",
         "twig": "the small language of --where, watch maps and rules, and its built-ins",
         "watch": "following a read command's result as it changes"}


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

