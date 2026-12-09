"""`grovy twig` with no expression: an interactive shell over grovy's commands and twig (docs/DESIGN.md, "The twig
REPL"). It is a frontend only: commands run through the daemon's dispatcher as whoever this process is (`local`, or
the session whose pane it runs in: never the user), twig runs here, pure, on values already fetched.

A line is one of:
    files list ~ --where '_.size > 1000'     a command, in the CLI's grammar (cmdcli.parse_args); its result is $N;
                                             a destructive one asks first when interactive (--yes doesn't)
    @pc files list ~                         the same on another machine (peer forwarding)
    $1.map(_.name)                           twig, with earlier results in scope ($1, $2, ..., names bound by let);
    _.size                                   a function at the top is applied to the last result (`_` = the last)
    files list ~ | _.filter(_.size > 10)     a command's result through twig stages (each applied to the previous)
    let big = $1.filter(_.size > 1000)       a binding (any line's value)
    run EXPR                                 EXPR gives a Callable {cmd, args} or a list of them: shown, confirmed if
                                             destructive, run in order on this REPL's own authority (`run --yes`)
    watch [--count N] [--min S] CMD [| twig] follows a read command (the twig runs on the server: map)
    follow EXPR                              prints a stream (a handle, an id, or a record with `content`) as it grows
    copy [--on-conflict skip] SRC DST        a file or folder; pc:/path is on another machine (relayed through here:
                                             it stops with the REPL; one machine on both ends: a transfer job)
    !PROG ARGS... [< EXPR] [2>&1] [&]        run a program (exec.new, never a shell) in this REPL's folder, its
                                             output as it comes; Ctrl-C stops it; its record ($N) has exit_code.
                                             < $3: stdin from a stream (or text); &: in the background
    search WORDS [--kind file], ? WORDS      everything grovy knows (search.find): sessions, messages, commands,
                                             files by name, processes, pages, machines, ...; `run $N.hits.0.actions.0`
    cd [DIR | -], pwd                        this REPL's folder: relative paths in commands are from it
    ls find grep cat head tail du diff       short for the files commands a shell has (files list, files find,
    sha256sum md5sum chmod ln TARGET LINK    files line find, files get, files usage get, files diff get, files hash
                                             get, files set, files new --link): `help files` lists them all; e.g.
                                             find ~/dev --where '_.name.glob("*.py") && _.mtime > now - duration("1d")'
    help [NOUN[.VERB] | twig], exit
In a command's words, `$N`, `$name` and `$N.field...` are replaced by those values (text as is, anything else JSON),
and `${name}` / `${N.field}` inside a word or "double quotes" too (`${dir}/a.txt`); a value is never an option. A
twig argument (--where) may use `$N`, `$name` (not `${...}`): they are sent along as literals, with `now`.
`grovy twig -` reads lines from stdin (scriptable): results printed one after another (--json: one JSON line each).
"""
import json
import os
import re
import shlex
import sys
import time

from . import cmdcli, cmdclient, core, render as render_mod, tui, twig
from .render import lines as render_lines
from .cmdclient import CommandError

HISTORY = "twig_history"
FUEL = twig.DEFAULT_FUEL
HELP = __doc__.split("A line is one of:\n", 1)[1]
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
REF = re.compile(r"\$(?:\d+|[A-Za-z_][A-Za-z0-9_]*)(?:\.(?:\d+|[A-Za-z_][A-Za-z0-9_]*))*")
REF_INNER = re.compile(r"(?:\d+|[A-Za-z_][A-Za-z0-9_]*)(?:\.(?:\d+|[A-Za-z_][A-Za-z0-9_]*))*")


# A shell's names for the files commands (only as a line's first word, and only when not bound by let): the words
# after them are the command's own (its positional arguments and --options), never a shell's syntax.
ALIASES = {"ls": "files list", "find": "files find", "grep": "files line find", "cat": "files get",
           "head": "files get --head 10", "tail": "files get --tail 10", "du": "files usage get",
           "diff": "files diff get", "sha256sum": "files hash get", "md5sum": "files hash get --algorithm md5",
           "chmod": "files set --mode", "ln": "files new --link"}
SHOWS = ("cat", "head", "tail")   # these print the file's bytes (as follow does), its record still being $N


def unalias(text, bindings=()):
    """A line whose first word is a shell name (ALIASES), as the command it stands for."""
    word = text.split(None, 1)[0] if text.strip() else ""
    if word in ALIASES and word not in bindings:
        rest = text[len(word):]
        if word == "ln" and rest.split(None, 1)[:1] == ["-s"]:   # (a link is always symbolic here)
            rest = rest.lstrip()[2:]
        return ALIASES[word] + rest
    return text


CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\xad؜᠎​-‏‪-‮⁠-⁩﻿]")   # all but \t and \n (bidi too: tui.safe)


class ReplError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


# ------------------------------------------------------------------------------------------------- reading lines
def _scan(text):
    """(index, char, inside_quotes) over text, with twig/shell quoting: '...' and "..." with backslash escapes."""
    q, esc = None, False
    for i, c in enumerate(text):
        if q:
            yield i, c, True
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == q:
                q = None
        else:
            if c in "'\"":
                q = c
                yield i, c, True
            else:
                yield i, c, False


def split_pipes(line):
    """The stages of a line: split at each `|` outside quotes that isn't part of `||` or `|>`."""
    out, start = [], 0
    for i, c, quoted in _scan(line):
        if quoted or c != "|":
            continue
        if line[i + 1:i + 2] in ("|", ">") or line[i - 1:i] == "|":
            continue
        out.append(line[start:i])
        start = i + 1
    out.append(line[start:])
    return [s.strip() for s in out]


def shell_words(text):
    """The line's words as typed, quotes kept: split at whitespace outside quotes ('...' takes no escapes, "..." and
    a bare backslash do, as in a shell). Raises ValueError for an unclosed quote."""
    out, cur, q, i, started = [], [], None, 0, False
    while i < len(text):
        c = text[i]
        if q == "'":
            cur.append(c)
            q = None if c == "'" else q
        elif q == '"':
            cur.append(c)
            if c == "\\" and i + 1 < len(text):
                cur.append(text[i + 1])
                i += 1
            elif c == '"':
                q = None
        elif c.isspace():
            if started:
                out.append("".join(cur))
                cur, started = [], False
        else:
            started = True
            cur.append(c)
            if c in "'\"":
                q = c
            elif c == "\\" and i + 1 < len(text):
                cur.append(text[i + 1])
                i += 1
        i += 1
    if q:
        raise ValueError("no closing quotation")
    if started:
        out.append("".join(cur))
    return out


def rewrite_refs(src):
    """`$N` → the history variable `__N`, `$name` → `name` (outside quotes): twig has no `$` names of its own."""
    out, i, quoted_at = [], 0, set(j for j, _, q in _scan(src) if q)
    while i < len(src):
        c = src[i]
        if c == "$" and i not in quoted_at:
            m = re.match(r"\d+", src[i + 1:])
            if m:
                out.append("__" + m.group(0))
                i += 1 + len(m.group(0))
                continue
            m = WORD.match(src[i + 1:])
            if m:
                out.append(m.group(0))
                i += 1 + len(m.group(0))
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _fn_words(desc, words):
    """The indexes of the words (as typed) that give a twig (fn-typed) argument's value, as cmdcli.parse_args reads
    them: `--field=V`, `--field V`, or a positional's place."""
    props = (desc.get("args") or {}).get("properties") or {}
    is_fn = lambda k: isinstance(props.get(k), dict) and "fn" in props[k]  # noqa: E731
    given = {w[2:].split("=", 1)[0].replace("-", "_") for w in words if w.startswith("--")}
    positional = [p for p in desc.get("positional") or [] if p not in given]
    out, i = [], 0
    while i < len(words):
        w = words[i]
        if w == "--":
            out += [j for j, p in zip(range(i + 1, len(words)), positional) if is_fn(p)]
            break
        if w.startswith("--") and len(w) > 2:
            k, eq, _ = w[2:].partition("=")
            k = k.replace("-", "_")
            if eq:
                if is_fn(k):
                    out.append(i)
            elif w == "--timeout" or (k in props and (props.get(k) or {}).get("type") != "boolean"):
                if is_fn(k) and i + 1 < len(words):
                    out.append(i + 1)
                i += 1
        elif positional:
            if is_fn(positional.pop(0)):
                out.append(i)
        i += 1
    return out


def _field_hint(msg, values):
    """For `unbound variable "size"` where a value at hand has a field size: say how to read it (`_.size`)."""
    m = re.search(r'unbound variable "([A-Za-z_][A-Za-z0-9_]*)"', msg)
    if not m:
        return ""
    for v in values:
        rec = v[0] if isinstance(v, list) and v and isinstance(v[0], dict) else v
        if isinstance(rec, dict) and m.group(1) in rec:
            return f" (a field: _.{m.group(1)}, or x.{m.group(1)} in x => ...)"
    return ""


def _unrefs(msg):
    return re.sub(r"\b__(\d+)\b", r"$\1", str(msg))


# ---------------------------------------------------------------------------------------------------- rendering
# (grovylib/render.py: the one renderer, shared with `grovy NOUN VERB` and `grovy watch`)
err_parts, is_handle, compact, pretty = (render_mod.err_parts, render_mod.is_handle, render_mod.compact,
                                         render_mod.pretty)


def render(v, desc=None, order=None, width=None):
    """Lines for a person (render.lines), with twig's `__N` said as the REPL's `$N` in an error."""
    out = render_lines(v, desc, order, width)
    return [_unrefs(x) for x in out] if isinstance(v, dict) and set(v) == {"$err"} else out


# ------------------------------------------------------------------------------------------------------ the REPL
class Repl:
    def __init__(self, out=None, err=None, interactive=False, as_json=False, machine=None, confirm=None):
        self.out, self.err = out or sys.stdout, err or sys.stderr
        self.interactive, self.as_json, self.machine = interactive, as_json, machine
        self.results = []      # $1, $2, ...
        self.bindings = {}     # let NAME = ...
        self.failed = 0        # the exit code of the last line that failed
        self._cmds = {}        # machine -> {name: summary}
        self._desc = {}        # (machine, name) -> command.get
        self.confirm = confirm or self._ask_tty
        self._explicit = None  # the machine a line names with @ (vs the REPL's default)
        self._order = None     # the field order the last line's twig wrote its records in (render.key_order)
        self._cwd = None       # `cd`: this REPL's folder, sent as the caller's with every call (cmdclient.CWD);
        self._oldcwd = None    # None until then: the process's

    @property
    def cwd(self):
        if self._cwd is not None:
            return self._cwd
        try:
            return os.getcwd()
        except OSError:
            return os.path.expanduser("~")

    # ---- output
    def say(self, text, style=None):
        print(tui.paint(text, style, stream=self.out) if style else text, file=self.out, flush=True)

    def show(self, v, desc=None, label=True, order=None):
        if self.as_json:
            print(json.dumps(v, ensure_ascii=False), file=self.out, flush=True)
            return
        if self.interactive and label:
            self.say(f"${len(self.results)}", "dim")
        for line in render(v, desc, order, None if self._tty() else 1 << 20):   # piped: never cut
            print(line, file=self.out)
        self.out.flush()

    def error(self, code, message):
        code, message = tui.safe(code), tui.safe(message)
        self.failed = CommandError.EXIT.get(code, 1)
        if self.as_json:
            print(json.dumps({"error": {"code": code, "message": message}}, ensure_ascii=False), file=self.out,
                  flush=True)
        else:
            print(tui.paint(f"error {code}: ", "red", stream=self.err) + tui.safe(message), file=self.err, flush=True)

    def _tty(self):
        try:
            return self.out.isatty()
        except (AttributeError, ValueError):
            return False

    def _ask_tty(self, question):
        if not self.interactive:
            return False
        try:
            return input(question + " [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False

    # ---- values
    def env_for(self, core_):
        """The REPL names a core uses: {name: value} for $N (as __N), let bindings it refers to freely, and `now`
        (seconds since 1970, as this machine's clock says when the line runs: twig itself has no clock)."""
        env = {}
        if "now" not in self.bindings and twig._free_in(core_[2], "now"):
            env["now"] = time.time()
        for i, v in enumerate(self.results, 1):
            if twig._free_in(core_[2], f"__{i}"):
                env[f"__{i}"] = v
        for k, v in self.bindings.items():
            if twig._free_in(core_[2], k):
                env[k] = v
        return env

    def compile(self, src):
        try:
            c = twig.parse(rewrite_refs(src))[0]
        except twig.TwigError as e:
            raise ReplError("invalid", _unrefs(f"twig {e.line}:{e.col}: {e.message}" if e.line else e.message))
        for n in sorted({int(x) for x in re.findall(r"__(\d+)", rewrite_refs(src))}):
            if not 1 <= n <= len(self.results) and twig._free_in(c[2], f"__{n}"):
                raise ReplError("not_found", f"no ${n} yet (results so far: ${len(self.results)})"
                                if self.results else f"no ${n}: no results yet")
        return c

    def literal_core(self, src):
        """A twig given as an argument (where, a watch's map), as text unless it uses REPL names: then its core,
        with each name bound to its value by a `let` around it, so the daemon (which has none of them) can run it."""
        c = self.compile(src)
        env = self.env_for(c)
        if not env:
            return src if "$" not in src else c
        body = c[2]
        for k, v in env.items():
            body = ["let", k, ["lit", v], body]
        return ["twig", c[1], body]

    def eval_twig(self, src, input_=None, has_input=False):
        c = self.compile(src)
        if not has_input and self.results and isinstance(c[2], list) and c[2][:1] == ["fn"]:
            input_, has_input = self.results[-1], True   # `_` = the last result
        kw = {"env": self.env_for(c), "fuel": FUEL}
        if has_input and isinstance(c[2], list) and c[2][:1] == ["fn"]:
            kw["input"] = input_
        elif has_input:
            raise ReplError("invalid", "a stage after | is a function of the value piped in: use _ (e.g. "
                                       "_.filter(_.size > 10)), or a built-in's name (len)")
        got = twig.run(c, **kw)
        if isinstance(got, dict) and set(got) == {"$err"}:
            code, msg = err_parts(got["$err"])
            hint = _field_hint(msg, ([input_] if has_input else []) + list(kw["env"].values()) +
                               self.results[-1:]) if code == "unbound" else ""
            raise ReplError("failed", _unrefs(f"twig: {code}: {msg}{hint}"))
        self._order = render_mod.key_order(c)
        return got

    def stage(self, src, value):
        """A twig stage after `|`, applied to value. A bare built-in name (len, keys...) is applied too."""
        if src in twig.ARITY and WORD.fullmatch(src):
            src = f"{src}(_)"
        return self.eval_twig(src, value, True)

    # ---- commands
    def commands(self, machine, fresh=False):
        """The machine's commands, cached; `fresh`: asked again if the cache is over 5 s old (a plugin loaded since)."""
        at = self._cmds.get(machine, (None, 0))[1]
        if machine not in self._cmds or (fresh and time.monotonic() - at > 5):
            got = cmdclient.call("command.list", timeout=10.0, machine=machine)
            self._cmds[machine] = ({c["name"]: c for c in got if isinstance(c, dict) and "name" in c},
                                   time.monotonic())
        return self._cmds[machine][0]

    def describe(self, name, machine):
        k = (machine, name)
        if k not in self._desc:
            self._desc[k] = cmdcli.describe(name, machine)
        return self._desc[k]

    def find_command(self, words, machine):
        """(name, rest) if the words start with a command (NOUN VERB, or noun.verb), else None."""
        if not words:
            return None
        try:
            names = self.commands(machine)
        except CommandError:
            if machine is not None and len(words) > 1 and WORD.fullmatch(words[0]) and WORD.fullmatch(words[1]):
                raise   # that machine's commands can't be listed: say why, not "not twig"
            names = {}
        for attempt in (0, 1):
            if "." in words[0] and words[0] in names:
                return words[0], words[1:]
            for n in (4, 3, 2):
                if len(words) >= n and all(WORD.fullmatch(w) for w in words[:n]):
                    if ".".join(words[:n]) in names:
                        return ".".join(words[:n]), words[n:]
            if attempt or not (len(words) > 1 and WORD.fullmatch(words[0]) and WORD.fullmatch(words[1])):
                return None
            names = self.commands(machine, fresh=True)   # NOUN VERB unknown: maybe a plugin loaded since (an error
            # listing them is said as it is, never as "no such command")
        return None

    def expand(self, raw):
        """A command word as typed (quotes included): unquoted, `$...` is a REPL value (text as is, anything else
        JSON), and so is the value of `--field=$...`; a quoted word is its text, `$` and all, but for `${...}` inside
        it unquoted or in double quotes (interpolate). An expanded value is always a value, never an option: one
        starting with - must be given as --field=$x."""
        if "${" in raw:
            return self.interpolate(raw)
        quoted = any(c in raw for c in "'\"\\")
        try:
            word = shlex.split(raw)[0] if quoted else raw
        except (ValueError, IndexError):
            raise ReplError("invalid", f"can't read {raw!r}")
        if quoted:
            return word
        if word.startswith("--") and "=$" in word:
            k, _, v = word.partition("=")
            return k + "=" + self._text(self._value(v))
        if not word.startswith("$") or word == "$":
            return word
        try:
            v = self._text(self._value(word))
        except ReplError as e:
            if REF.fullmatch(word) or e.code == "not_found":
                raise
            raise ReplError(e.code, f"{e.message} (a value inside a word: ${{name}}, e.g. ${{dir}}/a.txt)")
        if v.startswith("-"):
            raise ReplError("invalid", f"{word} is {v[:40]!r}, which would read as an option: give it as --FIELD={word}")
        return v

    def _resolved(self, desc, args, machine):
        """The arguments as you confirm them: on this machine, a path argument as the daemon will resolve it
        (canonical; an entry's folder canonical, its last part kept), so `..` or a link shows what it names."""
        if machine is not None:
            return args
        from . import corecmds   # (only for a destructive line)
        props = (desc.get("args") or {}).get("properties") or {}
        out = dict(args)
        for k, v in args.items():
            ref = (props.get(k) or {}).get("$ref")
            if isinstance(v, str) and ref in ("grovy:path", "grovy:entry"):
                try:
                    if ref == "grovy:entry":
                        out[k] = corecmds.canonical_entry(v, self.cwd, k)
                    else:
                        out[k] = os.path.realpath(os.path.join(self.cwd, os.path.expanduser(v)))
                except Exception:   # (refused there too: the daemon says why)
                    pass
        return out

    def interpolate(self, raw):
        """A word with `${N}`, `${name}`, `${N.field}` (up to the first }) replaced by those values' text, unquoted
        or inside "double quotes" ('single quotes' keep it as typed; \\$ too). Quotes and backslashes are read as
        the shell reads them; the result is one word, whatever spaces a value has, and never an option: a word whose
        first character comes from a value can't start with -."""
        out, q, i, n, lead = [], None, 0, len(raw), None   # lead: the literal text before the first value
        while i < n:
            c = raw[i]
            if q == "'":
                if c == "'":
                    q = None
                else:
                    out.append(c)
                i += 1
            elif c == "\\" and i + 1 < n:
                if q == '"' and raw[i + 1] not in '"\\$':
                    out.append(c)
                out.append(raw[i + 1])
                i += 2
            elif q is None and c in "'\"":
                q, i = c, i + 1
            elif q == '"' and c == '"':
                q, i = None, i + 1
            elif c == "$" and raw[i + 1:i + 2] == "{":
                j = raw.find("}", i + 2)
                inner = raw[i + 2:j].strip() if j > 0 else ""
                if j < 0 or not REF_INNER.fullmatch(inner):
                    raise ReplError("invalid", f"{raw[i:j + 1 if j > 0 else n]}: ${{N}}, ${{name}} or ${{N.field}}")
                v = self._text(self._value("$" + inner))
                if lead is None:
                    lead = "".join(out)
                out.append(v)
                i = j + 1
            else:
                out.append(c)
                i += 1
        if q:
            raise ReplError("invalid", f"can't read {raw!r}: no closing quotation")
        word = "".join(out)
        if lead is not None and word.startswith("-") and not lead.strip("-"):   # `${x}`, `-${x}`: never an option
            raise ReplError("invalid", f"{raw} is {word[:40]!r}, which would read as an option: give it as "
                                       f"--FIELD={raw}")
        return word

    @staticmethod
    def _text(v):
        return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)

    def _value(self, src):
        c = self.compile(src)
        got = twig.run(c, env=self.env_for(c), fuel=FUEL)
        if isinstance(got, dict) and set(got) == {"$err"}:
            raise ReplError("failed", _unrefs(f"{src}: {err_parts(got['$err'])[1]}"))
        return got

    def parse_command(self, text, machine):
        try:
            raw = shell_words(text)   # quotes kept, so expand knows what was quoted
            words = [(shlex.split(w) or [""])[0] for w in raw]
        except (ValueError, IndexError) as e:
            raise ReplError("invalid", f"can't read the line: {e}")
        found = self.find_command(words, machine)
        if found is None:
            return None
        name, rest = found
        words = raw[len(raw) - len(rest):]
        desc = self.describe(name, machine)
        # grovy's options stop where a verbatim rest begins (`exec new ssh --machine x`: the program's own words)
        head, tail = cmdcli.split_rest(desc, words)
        try:
            m = cmdcli._opt(head, "machine", str)
        except CommandError as e:
            raise ReplError(e.code, e.message)
        if m is not None:
            if machine is not None and m != machine:
                raise ReplError("invalid", f"two machines: @{machine} and --machine {m}")
            if m != machine:
                machine = m
                desc = self.describe(name, machine)
                head, more = cmdcli.split_rest(desc, head)
                tail = more + tail
        props = (desc.get("args") or {}).get("properties") or {}
        yes = "yes" not in props and "--yes" in head   # (a destructive command typed here asks first: --yes doesn't)
        head = [w for w in head if not (yes and w == "--yes")]
        words = head + tail
        for i in _fn_words(desc, words):   # a twig argument: values go in as literals ($x), never as spliced text
            if "${" in words[i]:
                raise ReplError("invalid", f"{words[i][:60]}: ${{...}} inside a twig argument would be its text "
                                           "spliced into the source; write $x there (sent as a literal)")
        words = [self.expand(w) for w in words]
        try:
            front, wait = cmdclient.wait_flag(desc, words[:len(head)])   # --wait, as the CLI: a job's promise, followed
            words = front + words[len(head):]
            args, opts = cmdcli.parse_args(desc, words)
        except CommandError as e:
            raise ReplError(e.code, e.message)
        opts["yes"], opts["wait"] = yes, wait
        for k, v in list(args.items()):   # a twig argument using REPL names gets them as literals
            if isinstance(props.get(k), dict) and "fn" in props[k] and isinstance(v, str):
                args[k] = self.literal_core(v)
        return name, args, opts, desc, machine

    def call(self, name, args, machine, timeout=30.0, wait=None):
        def asking(info):
            self.say(f"waiting on your phone: {name} needs your OK ({tui.safe(info.get('why') or '')})", "yellow")
        return cmdclient.call(name, args, timeout=timeout, machine=machine, on_ask=asking, wait=wait)

    # ---- lines
    def value_of(self, text, machine):
        """A line's value (a command, twig, or either through | stages): (value, desc or None)."""
        stages = split_pipes(text)
        self._order = None
        if not stages[0]:
            raise ReplError("invalid", "nothing before |")
        got = self.parse_command(stages[0], machine)
        desc = None
        if got is not None:
            name, args, opts, desc, machine = got
            # destructive, or replacing what is there (if_absent: false: the registry has no per-call destructive)
            risky = desc.get("destructive") or args.get("if_absent") is False
            if risky and self.interactive and not opts.get("yes"):
                shown = tui.safe(json.dumps(self._resolved(desc, args, machine), ensure_ascii=False))   # shown whole
                if not self.confirm(f"{name} {shown}" + (f" @{machine}" if machine else "") + " (destructive)?"):
                    raise ReplError("denied", f"not confirmed: {name} didn't run")
            value = self.call(name, args, machine, opts["timeout"])
            if opts.get("wait") is True and cmdclient.follows_output(value):   # a program, in the foreground
                value = self.foreground(value, machine)
            elif opts.get("wait") is not None:
                pid = cmdclient.promise_of(value)
                if pid is None:
                    raise ReplError("invalid", f"{name} ran, but its result has no promise to wait for")
                value = cmdclient.settle(pid, timeout=None if opts["wait"] is True else opts["wait"])
        else:
            if self._explicit is not None:   # (a default --machine applies to commands only)
                raise ReplError("invalid", f"@{self._explicit} goes before a command (twig runs here)")
            try:
                value = self.eval_twig(stages[0])
            except ReplError as e:
                words = stages[0].split()
                if e.code == "invalid" and len(words) > 1 and all(WORD.fullmatch(w) for w in words[:2]):
                    try:
                        self.commands(None)
                        why = f"no command {words[0]}.{words[1]} (help lists them; grovy help {words[0]})"
                    except CommandError as ce:
                        why = ce.message
                    raise ReplError("not_found", f"{why}, and not twig ({e.message})")
                raise
        for s in stages[1:]:
            if not s:
                raise ReplError("invalid", "nothing after |")
            value, desc = self.stage(s, value), None
        return value, desc

    def line(self, text):
        """Run one line. Returns False to stop (exit)."""
        text = text.strip()
        if not text or text.startswith("#") or text.startswith("//"):
            return True
        was = cmdclient.CWD
        if self._cwd is not None:
            cmdclient.CWD = self._cwd
        try:
            return self._line(text)
        except ReplError as e:
            self.error(e.code, e.message)
        except CommandError as e:
            self.error(e.code, _unrefs(e.message))
        except KeyboardInterrupt:
            if not self.interactive:
                raise   # a script stops (130): the next line may be a run --yes
            self.say("(interrupted)", "dim")
        except BrokenPipeError:
            raise   # the output was closed (`grovy twig - | head`): nothing more can be said
        except Exception as e:   # a bug here never ends the shell
            self.error("failed", f"internal error: {type(e).__name__}: {e}")
        finally:
            cmdclient.CWD = was
        return True

    def _line(self, text):
        machine, self._explicit = self.machine, None
        if text.startswith("@"):
            m = re.match(r"@([A-Za-z0-9_.-]+)\s*(.*)$", text, re.S)
            if not m or not m.group(2):
                raise ReplError("invalid", "@MACHINE COMMAND ...")
            machine, text = m.group(1), m.group(2)
            self._explicit = machine
        word = text.split(None, 1)[0]
        rest = text[len(word):].strip()
        if word in ("exit", "quit") and not rest:
            return False
        if word == "help":
            return self.help(rest, machine)
        if word == "cd" and "cd" not in self.bindings:
            return self.cd(rest)
        if word == "pwd" and not rest and "pwd" not in self.bindings:
            self.say(self.cwd)
            return True
        if text.startswith("!") and (self._shell_escape(text) or re.match(r"!(\.{0,2}/|~/)", text)):
            return self.bang(text[1:], machine)
        if text.startswith("?") or (word == "search" and "search" not in self.bindings):
            text = self.search_line(text)
            word, rest = "search", text[len("search"):].strip()
        if WORD.fullmatch(text) and text not in self.bindings and self._is_noun(text, machine):
            return self.help(text, machine)   # `files`: what can be done to one (as `grovy files` does)
        if word == "let":
            m = re.match(r"let\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$", text, re.S)
            if m and not self._parses(text):
                name = m.group(1)
                if name == "_" or name.startswith("__") or name in twig.KEYWORDS:
                    raise ReplError("invalid", f"can't bind {name!r}")
                value, _ = self.value_of(m.group(2), machine)
                self.bindings[name] = value
                if self.as_json:
                    self.show(value, label=False)
                else:
                    self.say(f"{name} = " + compact(value, 70), "dim")
                return True
        if word == "run":
            return self.run(rest, machine)
        if word == "watch":
            return self.watch(rest, machine)
        if word == "follow":
            return self.follow(rest)
        if word == "copy":
            return self.copy(rest, machine)
        value, desc = self.value_of(unalias(text, self.bindings), machine)
        self.results.append(value)
        if word in SHOWS and word not in self.bindings and "|" not in text and isinstance(value, dict) \
                and isinstance(value.get("content"), dict) and not self.as_json:
            return self.follow(f"${len(self.results)}")
        self.show(value, desc, order=self._order)
        return True

    @staticmethod
    def search_line(text):
        """`? WORDS [--opts] [| twig]` and `search WORDS ...` as `search find "WORDS" ...`: the words before the
        first option are one query (search.find). `search find ...` and `search` alone stay as they are (`search
        find` alone looks for the word find). An unpaired quote is a letter of the query (`? don't`)."""
        try:
            stages = split_pipes(text)
        except ValueError:
            stages = [text]
        head = stages[0].strip()
        body = head[1:] if head.startswith("?") else head[len("search"):]
        try:
            ws = shell_words(body)
        except ValueError:   # a quote left open: the words as they are (no option can follow an open quote)
            ws = body.split()
            ws = [" ".join(ws)] if ws else []
        alone = not head.startswith("?") and ws == ["find"]
        if not ws or ws[0].startswith("-") or (not head.startswith("?") and ws[0] == "find" and not alone):
            if head.startswith("?"):
                raise ReplError("invalid", "? WORDS: what to search for (search WORDS does the same)")
            return text
        n = next((i for i, w in enumerate(ws) if w.startswith("--")), len(ws))
        words = [w[1:-1] if len(w) > 1 and w[0] in "'\"" and w[-1] == w[0] else w for w in ws[:n]]
        new = "search find " + quoted(" ".join(words)) + "".join(" " + w for w in ws[n:])
        return " | ".join([new] + stages[1:])

    def cd(self, rest):
        """`cd [DIR | -]`: this REPL's folder (no DIR: your home; -: the one before). Relative paths in commands are
        from it. This machine's: a command for another machine carries no folder (give its paths whole)."""
        if self._explicit is not None:
            raise ReplError("invalid", "cd is this machine's folder: a call to another machine carries none (give "
                                       "its paths whole, or ~/...)")
        try:
            words = [self.expand(w) for w in shell_words(rest)]
        except ValueError as e:
            raise ReplError("invalid", f"can't read the line: {e}")
        if len(words) > 1:
            raise ReplError("invalid", "cd [DIR | -]: one folder")
        if words and words[0] == "-":
            if self._oldcwd is None:
                raise ReplError("invalid", "cd -: no folder before this one")
            target = self._oldcwd
        else:
            target = os.path.normpath(os.path.join(self.cwd, os.path.expanduser(words[0] if words else "~")))
        if not os.path.isdir(target):
            raise ReplError("not_found" if not os.path.exists(target) else "invalid",
                            f"{tui.safe(target)}: {'no such folder' if not os.path.exists(target) else 'not a folder'}")
        if not os.access(target, os.X_OK):
            raise ReplError("denied", f"{tui.safe(target)}: you can't enter it")
        self._oldcwd, self._cwd = self.cwd, target
        if words and words[0] == "-":
            self.say(self.cwd)
        return True

    def help(self, rest, machine):
        """`help`: this shell's lines; `help NOUN`, `help NOUN.VERB` (or NOUN VERB), `help twig`: as `grovy help`."""
        if not rest:
            self.out.write(HELP)
            return True
        import contextlib
        a = type("A", (), {"what": rest.split(), "json": False, "machine": machine})()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            code = cmdcli.cmd_help(a)
        if code:
            self.failed = code
        return True

    def _is_noun(self, word, machine):
        try:
            return any(n.startswith(word + ".") for n in self.commands(machine))
        except CommandError:
            return False

    def _shell_escape(self, text):
        """`!ls`: a program to run, not twig's `!x` (a name of ours, a keyword, a call of a twig function such as
        `!any(...)`, or not a name at all). `!sort` alone is a program: twig's functions are only ever called."""
        m = WORD.match(text[1:])
        if not m or m.group(0) in self.bindings or m.group(0) in twig.KEYWORDS or m.group(0) == "_":
            return False
        return m.group(0) not in twig.ARITY or not text[1 + m.end():].lstrip().startswith(("(", "."))

    @staticmethod
    def who():
        s = os.environ.get("GROVY_SESSION") or os.environ.get("CCS_SESSION")
        return "session " + s if s else "local"

    @staticmethod
    def _parses(text):
        try:
            twig.parse(rewrite_refs(text))
            return True
        except twig.TwigError:
            return False

    # ---- run: Callables as data, called on this REPL's authority
    def run(self, rest, machine):
        yes = False
        if rest.startswith("--yes"):
            yes, rest = True, rest[5:].strip()
        if not rest:
            raise ReplError("invalid", "run EXPR: a Callable {cmd, args}, or a list of them")
        value, _ = self.value_of(rest, machine)
        calls = value if isinstance(value, list) else [value]
        if not calls:
            self.say("(nothing to run)", "dim")
            return True
        for i, c in enumerate(calls, 1):
            # (a label is for people; machine: where it runs, as search.find's hits from another machine say)
            if not (isinstance(c, dict) and isinstance(c.get("cmd"), str)
                    and set(c) <= {"cmd", "args", "label", "machine"}
                    and isinstance(c.get("args", {}), dict) and isinstance(c.get("machine", ""), str)):
                raise ReplError("invalid", f"run: #{i} isn't a Callable {{cmd, args}}: {compact(c)}")
        where = [c.get("machine") or machine for c in calls]
        descs = []
        for c, m in zip(calls, where):
            d = self.describe(c["cmd"], m)
            if d.get("user_only"):
                raise ReplError("denied", f"{c['cmd']} is yours alone: it runs only from the phone (nothing ran)")
            descs.append(d)
        # asked first: destructive, or with your full power (exec.new: a hit's argv is data, not what you typed)
        risky = [c["cmd"] for c, d in zip(calls, descs) if d.get("destructive") or d.get("full_power")]
        for i, (c, m) in enumerate(zip(calls, where), 1):
            flag = (" (full power)" if descs[i - 1].get("full_power") else " (destructive)") if c["cmd"] in risky \
                else ""
            shown = (tui.safe(json.dumps(c.get("args", {}), ensure_ascii=False)) if c["cmd"] in risky
                     else compact(c.get("args", {}), 200))   # what you confirm is shown whole
            self.say(f"  {i}. {tui.safe(c['cmd'])} {shown}{flag}" + (f" @{tui.safe(m)}" if m else ""))
        if risky and not yes and not self.confirm(f"run {len(calls)} call{'s' if len(calls) > 1 else ''}, "
                                                  f"{len(risky)} destructive or with full power?"):
            raise ReplError("denied", "not confirmed: nothing ran" + ("" if self.interactive else
                                                                       " (run --yes to run without asking)"))
        out = []
        for i, (c, m) in enumerate(zip(calls, where), 1):
            try:
                out.append(self.call(c["cmd"], c.get("args") or {}, m))
            except CommandError as e:
                ran = f"{i - 1} of {len(calls)} ran" if i > 1 else "none ran"
                if out:   # what did run is kept: its results are the next $N
                    self.results.append(out)
                    self.show(out)
                raise ReplError(e.code, f"#{i} {c['cmd']}: {e.message} ({ran}"
                                + (f", their results are ${len(self.results)}" if out else "")
                                + "; the rest were not tried)")
        value = out if isinstance(value, list) else out[0]
        self.results.append(value)
        self.show(value)
        return True

    # ---- watch: the server's watch, mapped there
    def watch(self, rest, machine):
        count, mi, text = None, 0.0, rest
        while text.startswith("--"):
            m = re.match(r"--(count|min)[ =](\S+)\s*(.*)$", text, re.S)
            if not m:
                raise ReplError("invalid", "watch [--count N] [--min S] COMMAND [| twig]")
            try:
                count, mi = (int(m.group(2)), mi) if m.group(1) == "count" else (count, float(m.group(2)))
            except ValueError:
                raise ReplError("invalid", f"--{m.group(1)}: a number")
            text = m.group(3)
        stages = split_pipes(text)
        got = self.parse_command(stages[0], machine) if stages[0] else None
        if got is None:
            raise ReplError("invalid", "watch COMMAND [| twig]: a read command (grovy help to list them)")
        name, args, wopts, desc, machine = got
        if wopts.get("wait") is not None:
            raise ReplError("invalid", "--wait follows a job's promise once: not in a watch")
        if not desc.get("read"):
            raise ReplError("invalid", f"{name} isn't a read command: only those can be watched")
        mapped = None
        if len(stages) > 1:
            cores = []
            for s in stages[1:]:
                if not s:
                    raise ReplError("invalid", "nothing after |")
                s = f"{s}(_)" if s in twig.ARITY and WORD.fullmatch(s) else s
                c = self.literal_core(s)
                c = self.compile(c) if isinstance(c, str) else c
                if not (isinstance(c[2], list) and c[2][:1] == ["fn"]) and not (c[2][:1] == ["let"]):
                    raise ReplError("invalid", "a stage after | is a function of the value: use _")
                cores.append(c[2])
            body = "$in"
            for c in cores:
                body = ["apply", c, body]
            mapped = ["twig", twig.VERSION, ["fn", ["$in"], body]] if len(cores) > 1 else ["twig", twig.VERSION,
                                                                                          cores[0]]
        last, n = None, 0
        it = cmdclient.watch(name, args, map=mapped, min_interval=mi, machine=machine)
        try:
            for m in it:
                n += 1
                if "error" in m:
                    self.error(*err_parts(m["error"]))
                else:
                    last = m.get("result")
                    if self.interactive:
                        print("\x1b[H\x1b[2J", end="", file=self.out)
                        self.say(f"watch {name} · {time.strftime('%H:%M:%S')} · Ctrl-C to stop", "dim")
                    self.show(last, None if mapped else desc, label=False)
                    if not self.interactive and not self.as_json:
                        self.say("--", "dim")
                if count is not None and n >= count:
                    break
        except KeyboardInterrupt:
            pass
        finally:
            it.close()
        if last is not None:
            self.results.append(last)
            if self.interactive:
                self.say(f"(the last value is ${len(self.results)})", "dim")
        return True

    # ---- copy: a file or a tree, across machines (xcopy: composed here, it stops with the REPL)
    def copy(self, rest, machine):
        usage = "copy [--on-conflict fail|skip|replace] SRC DST (pc:/path on another machine)"
        try:
            words = [self.expand(w) for w in shell_words(rest)]
        except ValueError as e:
            raise ReplError("invalid", f"can't read the line: {e}")
        mode = "fail"
        while words and words[0].startswith("--on-conflict"):
            k, _, v = words.pop(0).partition("=")
            if not v and words:
                v = words.pop(0)
            mode = v
        if len(words) != 2 or mode not in ("fail", "skip", "replace"):
            raise ReplError("invalid", usage)
        from . import xcopy
        last = [0.0]
        live = self.interactive and not self.as_json and self._tty()

        def shown(r):
            f = r.get("files") or {}
            total = r.get("total")
            of = f" of {total:,}" if isinstance(total, int) else ""
            return (f"{f.get('done', 0)}/{compact(f.get('total'))} files, {r.get('bytes', 0):,}{of} bytes"
                    + (f", {f['skipped']} skipped" if f.get("skipped") else "")
                    + (f", {f['failed']} failed" if f.get("failed") else ""))

        def progress(r):
            if live and time.monotonic() - last[0] > 0.2:
                last[0] = time.monotonic()
                print("\r\x1b[K" + tui.paint("copying: " + shown(r), "dim", stream=self.out), end="", file=self.out,
                      flush=True)
        c = xcopy.Copy(words[0], words[1], mode, progress, machine)
        try:
            report = c.run()
        except KeyboardInterrupt:
            if live:
                print("\r\x1b[K", end="", file=self.out)
            r = c.report
            self.results.append(r)
            if r.get("transfer"):   # a job: it goes on without us
                at = f" @{r['machine']}" if r.get("machine") else ""
                self.say(f"(stopped following: the transfer goes on; ${len(self.results)}; "
                         f"transfer get {r['transfer']}{at}, transfer cancel {r['transfer']}{at})", "dim")
            else:
                self.say(f"(stopped: {shown(r)}; the file being written was not placed; ${len(self.results)})", "dim")
            return True
        except CommandError as e:
            if live:
                print("\r\x1b[K", end="", file=self.out)
            if isinstance(e.data, dict) and "files" in e.data:   # how far it got is a value too
                self.results.append(e.data)
                raise ReplError(e.code, f"{e.message} (the report is ${len(self.results)})")
            raise
        if live:
            print("\r\x1b[K", end="", file=self.out)
        self.results.append(report)
        self.show(report)
        return True

    # ---- !PROG: a program (exec.new), in the foreground
    def bang(self, rest, machine):
        """`!PROG ARGS...`: exec.new on this REPL's authority, in its folder (another machine's: in your home there),
        its output shown as it comes; Ctrl-C stops it (a second one stops following). Its final record is the next
        $N, and a status other than 0 is the line's exit code. Shell-like words, never a shell: `< EXPR` gives its
        stdin (a stream: a handle, an id, a record with content or stdout; anything else as text), `2>&1` merges
        stderr into stdout, a last `&` runs it in the background (its job is $N: exec get, exec stop)."""
        try:
            raw = shell_words(rest)
        except ValueError as e:
            raise ReplError("invalid", f"can't read the line: {e}")
        background = bool(raw) and raw[-1] == "&"
        if background:
            raw.pop()
        words, merge, stdin, i = [], False, None, 0
        while i < len(raw):
            w = raw[i]
            if w == "2>&1":
                merge = True
            elif w == "<" or (w.startswith("<") and len(w) > 1 and w[1] not in "<'\""):
                src = w[1:] if w != "<" else (raw[i + 1] if i + 1 < len(raw) else "")
                i += 1 if w == "<" else 0
                if not src or stdin is not None:
                    raise ReplError("invalid", "< EXPR: one stdin (a stream, or text)")
                stdin = self._stdin(src)
            else:
                words.append(self.expand(w))
            i += 1
        if not words:
            raise ReplError("invalid", "!PROGRAM ARGS...: the program to run")
        args = {"argv": words, **({"merge": True} if merge else {}), **(stdin or {})}
        if machine is None:
            args["cwd"] = self.cwd
        res = self.call("exec.new", args, machine)
        if background or self.as_json:
            self.results.append(res if background else self.foreground(res, machine, quiet=True))
            self.show(self.results[-1])
            return True
        self.results.append(self.foreground(res, machine))
        return True

    def _stdin(self, src):
        v = src if re.fullmatch(r"[0-9a-f]{32}", src) else self._value(src)
        if isinstance(v, dict):
            for k in ("content", "stdout"):   # a file's record (files get), a program's (exec get)
                if isinstance(v.get(k), dict) and "$stream" in v[k]:
                    v = v[k]
                    break
        if isinstance(v, dict) and isinstance(v.get("$stream"), str):
            return {"stdin": v["$stream"]}
        if isinstance(v, str) and re.fullmatch(r"[0-9a-f]{32}", v):
            return {"stdin": v}
        return {"input": v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}

    def foreground(self, res, machine, quiet=False):
        """A program's output as it comes (cmdclient.foreground), then its status. Returns its final record."""
        if quiet:
            sink = lambda b: None   # noqa: E731
            out = err = sink
        else:
            out, err = cmdcli.output_sink(self.out), cmdcli.output_sink(self.err)
        try:
            rec = cmdclient.foreground(
                res, out, err, machine=machine,
                on_cancel=lambda: self.say("(stopping it: Ctrl-C again to stop following)", "dim"),
                note=lambda t: self.say(t, "dim"))
        except KeyboardInterrupt:
            at = f" @{machine}" if machine else ""
            self.results.append(res)
            self.say(f"(stopped following: ${len(self.results)}; exec get {res.get('job')}{at}, "
                     f"exec stop {res.get('job')}{at})", "dim")
            raise ReplError("failed", "not followed to its end") from None
        status = cmdclient.exit_status(rec)
        if status:
            self.failed = status
        if self.interactive and not quiet:
            why = (f"signal {rec.get('signal')}" if rec.get("signal") else
                   f"exit {rec.get('exit_code')}" if isinstance(rec.get("exit_code"), int) else rec.get("state"))
            self.say(f"(${len(self.results) + 1}: {why}" + (", time limit" if rec.get("timed_out") else "") + ")",
                     "dim" if not status else "yellow")
        return rec

    # ---- follow: a stream, as it grows
    def follow(self, rest):
        if not rest:
            raise ReplError("invalid", "follow EXPR: a stream handle, its id, or a record with content")
        v = rest if re.fullmatch(r"[0-9a-f]{32}", rest) else self.eval_twig(rest)
        if isinstance(v, dict) and isinstance(v.get("content"), dict):
            v = v["content"]
        sid = v.get("$stream") if isinstance(v, dict) else v if isinstance(v, str) else None
        if not isinstance(sid, str):
            raise ReplError("invalid", f"follow: not a stream: {compact(v)}")
        out = getattr(self.out, "buffer", None)
        try:
            for chunk in cmdclient.read(sid, follow=True):
                if b"\0" in chunk and self.interactive:
                    self.say(f"(binary: write it to a file with grovy stream get {sid} > FILE)", "dim")
                    return True
                if out is not None and not self._tty():   # piped: the bytes as they are
                    self.out.flush()
                    out.write(chunk)
                    out.flush()
                else:   # a terminal: escape sequences and other control characters shown, never obeyed
                    self.out.write(CONTROL.sub("?", chunk.decode("utf-8", "replace")))
                    self.out.flush()
        except KeyboardInterrupt:
            pass
        return True


# ------------------------------------------------------------------------------------------- the terminal side
def _completer(repl):
    import readline
    state = {"matches": []}

    def candidates(buf, text):
        machine = repl.machine
        if re.fullmatch(r"@[A-Za-z0-9_.-]*", buf):   # @pc: another machine (grovy peer ls)
            from . import completion
            return ["@" + m for m in sorted(completion.machines()) if ("@" + m).startswith(buf)]
        m = re.match(r"@([A-Za-z0-9_.-]+)\s+", buf)
        if m:
            machine, buf = m.group(1), buf[m.end():]
        stage = split_pipes(buf)[-1] if "|" in buf else buf
        for kw in ("run ", "watch ", "let "):
            if stage.startswith(kw):
                stage = stage[len(kw):]
                if kw == "let ":
                    stage = stage.split("=", 1)[1].lstrip() if "=" in stage else ""
        try:
            words = shlex.split(stage)
        except ValueError:
            words = stage.split()
        if stage and not stage.endswith(" ") and words:
            words = words[:-1]
        try:
            names = repl.commands(machine)
        except CommandError:
            names = {}
        if words and words[0] in ALIASES and words[0] not in repl.bindings:
            words = ALIASES[words[0]].split() + words[1:]
        found = repl.find_command(words, machine) if words else None
        if found is None:   # the command's words, or twig names
            prefix = ".".join(words + [text])
            outs = set()
            for n in names:
                if n.startswith(prefix):
                    parts = n.split(".")
                    outs.add(parts[len(words)])
            if not words:
                outs |= {k for k in list(repl.bindings) + ["run", "watch", "follow", "copy", "let", "help", "exit"]
                         + list(ALIASES)
                         if k.startswith(text)}
                outs |= {k for k in twig.ARITY if k.startswith(text)}
            return sorted(o for o in outs if o.startswith(text))
        name, rest = found
        try:
            desc = repl.describe(name, machine)
        except CommandError:
            return []
        props = (desc.get("args") or {}).get("properties") or {}
        if text.startswith("--"):
            return ["--" + k for k in props if ("--" + k).startswith(text)] + \
                   [o for o in ("--json", "--timeout") if o.startswith(text)]
        field = None
        if rest and rest[-1].startswith("--"):
            field = rest[-1][2:].split("=", 1)[0].replace("-", "_")
        else:
            pos = [p for p in (desc.get("positional") or []) if p not in {w[2:] for w in rest if w.startswith("--")}]
            n = len([w for w in rest if not w.startswith("--")])
            field = pos[n] if n < len(pos) else None
        sch = props.get(field) if field else None
        ref = sch.get("$ref") if isinstance(sch, dict) else None
        if ref in ("grovy:path", "grovy:entry") and machine is None:   # your own files, as your shell would complete them
            return _paths(text, repl.cwd)
        if ref:
            return [c for c in cmdclient.complete(ref, text, machine=machine) if isinstance(c, str)]
        if isinstance(sch, dict) and isinstance(sch.get("enum"), list):
            return [e for e in sch["enum"] if isinstance(e, str) and e.startswith(text)]
        return []

    def complete(text, i):
        if i == 0:
            try:
                state["matches"] = completions(candidates, readline.get_line_buffer()[:readline.get_endidx()],
                                               readline.get_begidx())
            except Exception:   # completion must never break the prompt
                state["matches"] = []
        return state["matches"][i] if i < len(state["matches"]) else None
    return complete


def word_at(buf):
    """(start, raw, value, quote) of the word the cursor ends: where it starts in buf, as typed, what it reads as
    (quotes and backslashes taken out) and the quote still open in it, if any."""
    i, start, value, q, esc = 0, 0, [], None, False
    while i < len(buf):
        c = buf[i]
        if esc:
            value.append(c)
            esc = False
        elif q == "'":
            if c == "'":
                q = None
            else:
                value.append(c)
        elif q == '"':
            if c == "\\" and i + 1 < len(buf):
                esc = True
            elif c == '"':
                q = None
            else:
                value.append(c)
        elif c.isspace() or c in "|()[]{},":
            start, value = i + 1, []
        elif c in "'\"":
            q = c
        elif c == "\\":
            esc = True
        else:
            value.append(c)
        i += 1
    return start, buf[start:], "".join(value), q


SPECIAL = set(" \t\n'\"\\|()[]{},;&<>$*?!#`")


def quoted(text, quote=None):
    """A completion as it must be typed: inside an open quote, that quote's escapes; else a backslash before each
    character the line would read otherwise (a space, a quote, |, $ ...)."""
    if quote == "'":
        return "'" + text.replace("'", "'\\''")
    if quote == '"':
        return '"' + "".join("\\" + c if c in '"\\$' else c for c in text)
    return "".join("\\" + c if c in SPECIAL else c for c in text)


def completions(candidates, buf, begidx):
    """What readline puts in place of buf[begidx:] for each candidate. The word is the shell's (an escaped space or
    a quote is inside it, whatever readline's delimiters cut), its candidates are given unquoted and come back
    quoted the way the word was begun."""
    start, raw, value, q = word_at(buf)
    lead = buf[start:begidx] if begidx >= start else ""
    out = []
    for c in candidates(buf[:start] + raw + (q or ""), value):   # (the quote closed: shlex reads the words)
        typed = quoted(c, q)
        if typed.startswith(lead):
            out.append(typed[len(lead):])
    return out


def _paths(text, cwd=None):
    """Names that complete `text` as a path (relative ones from `cwd`, the REPL's folder), as they would be typed."""
    import glob
    base = os.path.expanduser(text) if text.startswith("~") else text
    root = "" if os.path.isabs(base) or cwd is None else os.path.join(cwd, "")
    out = []
    for p in sorted(glob.glob(glob.escape(root + base) + "*"))[:200]:
        rel = p[len(root):]
        shown = text + rel[len(base):] if text.startswith("~") else rel
        out.append(shown + ("/" if os.path.isdir(p) else ""))
    return out


def interactive(machine=None, as_json=False):
    """The prompt loop, with readline history (in the state folder) and tab completion."""
    repl = Repl(interactive=True, as_json=as_json, machine=machine)
    hist = os.path.join(core.state_dir(), HISTORY)
    try:
        import readline
        readline.set_completer_delims(" \t\n|()[]{},")
        readline.set_completer(_completer(repl))
        readline.parse_and_bind("tab: complete")
        try:
            readline.read_history_file(hist)
        except OSError:
            pass
        readline.set_history_length(2000)
    except ImportError:
        readline = None
    who = os.environ.get("GROVY_SESSION") or os.environ.get("CCS_SESSION")
    repl.say(f"grovy twig: commands run as {'session ' + who if who else 'local'} (never as you: what is yours alone "
             "is on the phone). help, exit.", "dim")
    try:
        while True:
            try:
                where = tui.short(repl.cwd)
                text = input(f"twig@{machine} {where}› " if machine else f"twig {where}› ")
            except EOFError:
                print(file=repl.out)
                break
            except KeyboardInterrupt:
                print(file=repl.out)
                continue
            if not repl.line(text):
                break
    finally:
        if readline is not None:
            try:
                os.makedirs(os.path.dirname(hist), exist_ok=True)
                readline.write_history_file(hist)
                os.chmod(hist, 0o600)
            except OSError:
                pass
    return 0


def from_stdin(stream=None, machine=None, as_json=False, out=None, err=None):
    """`grovy twig -`: each line of stdin, in order. The exit code is the last failing line's (0 if none failed)."""
    repl = Repl(out=out, err=err, interactive=False, as_json=as_json, machine=machine)
    try:
        for text in (stream or sys.stdin):
            if not repl.line(text):
                break
    except KeyboardInterrupt:   # Ctrl-C ends a script: the lines after it don't run
        return 130
    return repl.failed
