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
    help, exit
In a command's words, `$N`, `$name` and `$N.field...` are replaced by those values (text as is, anything else JSON);
a twig argument (--where) may use them too: they are sent along as literals.
`grovy twig -` reads lines from stdin (scriptable): results printed one after another (--json: one JSON line each).
"""
import json
import os
import re
import shlex
import sys
import time

from . import cmdcli, cmdclient, core, tui, twig
from .cmdclient import CommandError

HISTORY = "twig_history"
TIME_COLS = {"mtime", "updated", "created", "last_event", "ts", "since", "started"}
FUEL = twig.DEFAULT_FUEL
HELP = __doc__.split("A line is one of:\n", 1)[1]
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")   # all but \t and \n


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


def _unrefs(msg):
    return re.sub(r"\b__(\d+)\b", r"$\1", str(msg))


# ---------------------------------------------------------------------------------------------------- rendering
def err_parts(e):
    """(code, message) of an error value from anywhere (a command, twig, a peer): made safe to print, whatever shape."""
    if isinstance(e, dict):
        return tui.safe(e.get("code") or "failed"), tui.safe(e.get("message") or "")
    return "failed", tui.safe(e)


def is_handle(v):
    return isinstance(v, dict) and len(v) == 1 and next(iter(v)) in ("$stream", "$watch", "$promise", "$ref", "$call")


def compact(v, width=60):
    """One short line for a value (table cells, records' fields)."""
    if is_handle(v):
        k, hid = next(iter(v.items()))
        return f"‹{k[1:]} {str(hid)[:8]}›"
    if isinstance(v, dict) and set(v) == {"$err"}:
        return f"‹err {err_parts(v['$err'])[0]}›"
    if isinstance(v, dict) and set(v) == {"$unknown"}:
        return "‹unknown›"
    if v is None:
        return "none"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return twig.numstr(v)
    if isinstance(v, str):
        return tui.safe(v)
    text = tui.safe(json.dumps(v, ensure_ascii=False, separators=(", ", ": ")))
    return text if len(text) <= width else text[:width - 1] + "…"


def _cell(col, v):
    if col in TIME_COLS and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 1e8:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(v))
    return compact(v, 40)


def _scalar(v):
    return v is None or isinstance(v, (str, int, float, bool)) or is_handle(v)


def pretty(v, indent=0):
    """A value as indented, JSON-like text (handles short, strings quoted, control characters made safe)."""
    pad = "  " * indent
    one = _one_line(v)
    if one is not None and len(one) + len(pad) <= 100:
        return one
    if isinstance(v, list):
        return "[\n" + ",\n".join(pad + "  " + pretty(x, indent + 1) for x in v) + "\n" + pad + "]"
    if isinstance(v, dict) and not is_handle(v):
        return "{\n" + ",\n".join(f"{pad}  {_key(k)}: {pretty(x, indent + 1)}" for k, x in v.items()) + "\n" + pad + "}"
    return one if one is not None else compact(v)


def _key(k):
    return k if WORD.fullmatch(k) else json.dumps(tui.safe(k), ensure_ascii=False)


def _one_line(v, budget=200):
    if is_handle(v) or (isinstance(v, dict) and set(v) in ({"$err"}, {"$unknown"})):
        return compact(v)
    if isinstance(v, str):
        return json.dumps(tui.safe(v), ensure_ascii=False) if len(v) <= budget else None
    if _scalar(v):
        return compact(v)
    if isinstance(v, list):
        parts = [_one_line(x, budget) for x in v]
        return None if None in parts else "[" + ", ".join(parts) + "]"
    if isinstance(v, dict):
        parts = [(k, _one_line(x, budget)) for k, x in v.items()]
        return None if any(p is None for _, p in parts) else "{" + ", ".join(f"{_key(k)}: {p}" for k, p in parts) + "}"
    return compact(v)


def render(v, desc=None):
    """Lines for a person: a list of records with the same fields as a table, a record of short fields as aligned
    `key  value` lines, a list of scalars one a line, anything else as indented JSON-like text."""
    if isinstance(v, dict) and set(v) == {"$err"}:
        code, msg = err_parts(v["$err"])
        return [f"error {code}: {_unrefs(msg)}"]
    if isinstance(v, dict) and set(v) == {"$unknown"}:
        u = v["$unknown"]
        return [f"unknown: {tui.safe(u.get('reason') if isinstance(u, dict) else u)}"]
    if isinstance(v, list) and not v:
        return ["(none)"]
    if isinstance(v, list) and all(isinstance(r, dict) and not is_handle(r) for r in v):
        keys = list(v[0])
        if all(list(r) == keys or set(r) == set(keys) for r in v):
            cols = [c for c in ((desc or {}).get("columns") or []) if c in keys]
            cols = cols or [k for k in keys if all(_scalar(r[k]) for r in v)][:8] or keys[:8]
            if len(cols) < len(keys) and (desc or {}).get("columns") is None and len(keys) <= 8:
                cols = keys
            rows = [[_cell(c, r.get(c)) for c in cols] for r in v]
            lines, _ = tui.table(rows, header=[c.upper() for c in cols], cut_start=())
            return lines
    if isinstance(v, list) and all(_scalar(x) for x in v):
        return [compact(x, 200) if not isinstance(x, str) else tui.safe(x) for x in v]
    if isinstance(v, dict) and v and not is_handle(v) and all(_scalar(x) or _one_line(x, 60) is not None
                                                              for x in v.values()):
        w = min(20, max(len(k) for k in v))
        return [f"{tui.safe(k):<{w}}  " + (_cell(k, x) if _scalar(x) else _one_line(x, 60)) for k, x in v.items()]
    if isinstance(v, str):
        return [tui.safe(line) for line in v.split("\n")]
    return pretty(v).split("\n")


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

    # ---- output
    def say(self, text, style=None):
        print(tui.paint(text, style, stream=self.out) if style else text, file=self.out, flush=True)

    def show(self, v, desc=None, label=True):
        if self.as_json:
            print(json.dumps(v, ensure_ascii=False), file=self.out, flush=True)
            return
        if self.interactive and label:
            self.say(f"${len(self.results)}", "dim")
        for line in render(v, desc):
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
        """The REPL names a core uses: {name: value} for $N (as __N) and let bindings it refers to freely."""
        env = {}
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
            raise ReplError("failed", _unrefs(f"twig: {code}: {msg}"))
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
        JSON), and so is the value of `--field=$...`; a quoted word is its text, `$` and all. An expanded value is
        always a value, never an option: one starting with - must be given as --field=$x."""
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
        v = self._text(self._value(word))
        if v.startswith("-"):
            raise ReplError("invalid", f"{word} is {v[:40]!r}, which would read as an option: give it as --FIELD={word}")
        return v

    @staticmethod
    def _resolved(desc, args, machine):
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
                        out[k] = corecmds.canonical_entry(v, os.getcwd(), k)
                    else:
                        out[k] = os.path.realpath(os.path.join(os.getcwd(), os.path.expanduser(v)))
                except Exception:   # (refused there too: the daemon says why)
                    pass
        return out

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
        try:
            m = cmdcli._opt(words, "machine", str)
        except CommandError as e:
            raise ReplError(e.code, e.message)
        if m is not None:
            if machine is not None and m != machine:
                raise ReplError("invalid", f"two machines: @{machine} and --machine {m}")
            machine = m
        desc = self.describe(name, machine)
        props = (desc.get("args") or {}).get("properties") or {}
        yes = "yes" not in props and "--yes" in words   # (a destructive command typed here asks first: --yes doesn't)
        words = [self.expand(w) for w in words if not (yes and w == "--yes")]
        try:
            args, opts = cmdcli.parse_args(desc, words)
        except CommandError as e:
            raise ReplError(e.code, e.message)
        opts["yes"] = yes
        for k, v in list(args.items()):   # a stream handle given where a stream's id is taken: its id
            if (props.get(k) or {}).get("$ref") == "grovy:stream" and isinstance(v, str) and v.startswith("{"):
                try:
                    h = json.loads(v)
                except ValueError:
                    continue
                if is_handle(h) and isinstance(h.get("$stream"), str):
                    args[k] = h["$stream"]
        for k, v in list(args.items()):   # a twig argument using REPL names gets them as literals
            if isinstance(props.get(k), dict) and "fn" in props[k] and isinstance(v, str):
                args[k] = self.literal_core(v)
        return name, args, opts, desc, machine

    def call(self, name, args, machine, timeout=30.0):
        def asking(info):
            self.say(f"waiting on your phone: {name} needs your OK ({tui.safe(info.get('why') or '')})", "yellow")
        return cmdclient.call(name, args, timeout=timeout, machine=machine, on_ask=asking)

    # ---- lines
    def value_of(self, text, machine):
        """A line's value (a command, twig, or either through | stages): (value, desc or None)."""
        stages = split_pipes(text)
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
        except Exception as e:   # a bug here never ends the shell
            self.error("failed", f"internal error: {type(e).__name__}: {e}")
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
        if word == "help" and not rest:
            self.out.write(HELP)
            return True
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
        value, desc = self.value_of(text, machine)
        self.results.append(value)
        self.show(value, desc)
        return True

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
            if not (isinstance(c, dict) and isinstance(c.get("cmd"), str) and set(c) <= {"cmd", "args"}
                    and isinstance(c.get("args", {}), dict)):
                raise ReplError("invalid", f"run: #{i} isn't a Callable {{cmd, args}}: {compact(c)}")
        descs = []
        for c in calls:
            d = self.describe(c["cmd"], machine)
            if d.get("user_only"):
                raise ReplError("denied", f"{c['cmd']} is yours alone: it runs only from the phone (nothing ran)")
            descs.append(d)
        risky = [c["cmd"] for c, d in zip(calls, descs) if d.get("destructive")]
        for i, c in enumerate(calls, 1):
            flag = " (destructive)" if c["cmd"] in risky else ""
            shown = (tui.safe(json.dumps(c.get("args", {}), ensure_ascii=False)) if c["cmd"] in risky
                     else compact(c.get("args", {}), 200))   # what you confirm is shown whole
            self.say(f"  {i}. {c['cmd']} {shown}{flag}" + (f" @{machine}" if machine else ""))
        if risky and not yes and not self.confirm(f"run {len(calls)} call{'s' if len(calls) > 1 else ''}, "
                                                  f"{len(risky)} destructive?"):
            raise ReplError("denied", "not confirmed: nothing ran" + ("" if self.interactive else
                                                                       " (run --yes to run without asking)"))
        out = []
        for i, (c, d) in enumerate(zip(calls, descs), 1):
            try:
                out.append(self.call(c["cmd"], c.get("args") or {}, machine))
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
        name, args, _, desc, machine = got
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
            return _paths(text)
        if ref:
            return [c for c in cmdclient.complete(ref, text, machine=machine) if isinstance(c, str)]
        if isinstance(sch, dict) and isinstance(sch.get("enum"), list):
            return [e for e in sch["enum"] if isinstance(e, str) and e.startswith(text)]
        return []

    def complete(text, i):
        if i == 0:
            try:
                state["matches"] = candidates(readline.get_line_buffer()[:readline.get_begidx()] + text, text)
            except Exception:   # completion must never break the prompt
                state["matches"] = []
        return state["matches"][i] if i < len(state["matches"]) else None
    return complete


def _paths(text):
    import glob
    base = os.path.expanduser(text) if text.startswith("~") else text
    out = []
    for p in sorted(glob.glob(glob.escape(base) + "*"))[:200]:
        shown = text + p[len(base):] if text.startswith("~") else p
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
                text = input(f"twig@{machine}› " if machine else "twig› ")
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
