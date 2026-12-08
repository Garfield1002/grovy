"""How a session's Claude is launched: command line, --settings file (hooks, status line), instructions."""
import hashlib
import json
import os
import re
import shlex
import threading
import sys

from . import core, projects


# Events the adapter forwards. Anything else is ignored (exit 0, no output).
HOOK_EVENTS = ("SessionStart", "SessionEnd", "UserPromptSubmit", "PermissionRequest",
               "Notification", "Stop", "StopFailure", "PostToolUse", "SubagentStart", "SubagentStop")
# The ones still forwarded when fired inside a subagent (GROVY_SUBAGENT_HOOKS=1: all): requests waiting on the
# user, and what the phone's list of background work needs. The daemon never takes session state from them.
SUBAGENT_EVENTS = ("PermissionRequest", "Notification", "SubagentStart", "SubagentStop", "PostToolUse")


def claude_cmd():
    return core.env("CLAUDE", "claude")


# ⚙ → Model: the model grovy starts sessions with (`claude --model`), kept in the state dir for every device. None
# means Claude Code's own choice (the user's settings.json, or its default). The list is what the phone offers; any
# name `claude --model` accepts can be typed instead (an alias like "opus", a full name, a provider's id).
MODELS = (("claude-opus-5-5", "Opus 5.5"), ("claude-sonnet-5-5", "Sonnet 5.5"),
          ("claude-haiku-5-5", "Haiku 5.5"), ("claude-fable-5-2", "Fable 5.2"))
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,99}")   # never starts with "-": it can't become a flag
model_lock = threading.Lock()


def model_path():
    return os.path.join(core.state_dir(), "model.json")


def default_model():
    """The model chosen in ⚙ → Model, or None (Claude Code's own choice)."""
    try:
        with open(model_path(), encoding="utf-8") as f:
            m = json.load(f).get("model")
    except (OSError, ValueError, AttributeError):
        return None
    return m if isinstance(m, str) and MODEL_RE.fullmatch(m) else None


def set_default_model(model):
    """⚙ → Model: a model name, or None/"" for Claude Code's own choice. It applies to sessions started from now on
    (and to running ones on ⋯ → Update session, unless they were started with a model of their own)."""
    if model == "":
        model = None
    if model is not None and (not isinstance(model, str) or not MODEL_RE.fullmatch(model)):
        return 400, {"error": "not a model name (letters, digits and . _ - : / @ [ ])"}
    try:
        with model_lock:
            core.atomic_write_json(model_path(), {"model": model})
    except OSError as e:
        return 500, {"error": f"couldn't save it: {e}"}
    return 200, model_info()


def model_info():
    return {"model": default_model(), "choices": [{"id": i, "label": label} for i, label in MODELS]}


def model_args(extra_args):
    """`--model NAME` for a session about to start, unless its own arguments already pick one."""
    m = default_model()
    if not m or any(a == "--model" or a.startswith("--model=") for a in extra_args):
        return []
    return ["--model", m]


def grovy_cmd():
    """argv prefix that runs this CLI regardless of PATH or cwd."""
    return [sys.executable, os.path.join(core.HERE, "grovy.py")]


SESSION_ENV_VERSION = 1   # bump when start_session's environment changes (1: PYTHONPATH), so sessions show Update
# (GROVY_SOCK didn't bump it: a session started without it finds its own socket through GROVY_SESSION.)


def auto_mode_hints():
    """Auto mode's classifier can't know that grovy is local and blocked `grovy page publish` as "unsanctioned
    communication". These entries describe it (prose; the classifier reads them) and say that showing work to the
    user through grovy is fine. They cover grovy's own invocation only. "$defaults" keeps every built-in rule."""
    bin_ = GROVY_BIN
    return {
        "environment": ["$defaults",
                        f"**Org-specific CLIs**: grovy (`{bin_}`, also run as `python3 {core.HERE}/grovy.py`, and "
                        "`import grovy` in Python scripts) is the user's own tool that mirrors this Claude Code "
                        "session to the user's own phone. Its `page`, `note`, `progress`, `show` and `tail` "
                        "subcommands, and the Python functions grovy.note/progress/track/log/show, deliver only to "
                        "the user's grovy daemon on this machine over a private Unix socket, and the daemon shows the "
                        "content to the user alone. Nothing leaves the machine unless the user, on the phone, chooses "
                        "to share a page."],
        "allow": ["$defaults",
                  "grovy Display: showing work to the user through grovy (`grovy page publish|ls|rm`, `grovy note`, "
                  "`grovy progress`, `grovy show`, piping output into `grovy tail`, or the grovy Python functions) "
                  "is answering the user, not communication with others: not Unsanctioned Communication, External "
                  "System Writes, Unrequested Artifact Publish or Data Exfiltration. It covers only the grovy "
                  "invocation itself; judge any other command on the same line, including what is piped into "
                  "`grovy tail`, on its own."],
    }


def session_settings(name):
    """What a session started now gets via --settings: hooks, status line, auto-mode hints."""
    cmd = " ".join(_shquote(a) for a in grovy_cmd() + ["hook", name])

    def entry(timeout):
        return [{"hooks": [{"type": "command", "command": cmd, "timeout": timeout}]}]

    hooks = {ev: entry(10) for ev in HOOK_EVENTS}
    # The hook gives up on the daemon at PERMISSION_TIMEOUT+10, well before Claude kills it.
    hooks["PermissionRequest"] = [{"matcher": "*", **entry(core.PERMISSION_TIMEOUT + 30)[0]}]
    hooks["PostToolUse"] = [{"matcher": "*", **entry(10)[0]}]
    # The status line feeds the phone (model, effort, context) and then shows the user's own status line.
    status = {"type": "command", "command": " ".join(_shquote(a) for a in grovy_cmd() + ["statusline", name])}
    own = user_statusline()
    if own and isinstance(own.get("padding"), int):
        status["padding"] = own["padding"]
    return {"hooks": hooks, "statusLine": status, "autoMode": auto_mode_hints(),
            "permissions": {"additionalDirectories": [core.attachments_dir()]}}   # files sent from the phone


def session_fingerprint(name):
    """Identifies what a session started now would run with. Claude reads its settings only at start, so a
    session whose recorded fingerprint differs is out of date (offer ⋯ → Update session)."""
    import hashlib
    blob = {"settings": session_settings(name), "env": SESSION_ENV_VERSION}
    if core.home_env():   # passed to the session's environment (only when set, so default setups don't change)
        blob["config"] = core.home_env()
    blob = json.dumps(blob, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def hook_settings(name, file_name=None):
    """Settings file passed to claude via --settings; registers `grovy hook NAME` for our events.
    file_name lets a rename rewrite the file a running Claude already points at."""
    path = os.path.join(core.state_dir(), "hooks", f"{file_name or name}.json")
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    core.atomic_write_json(path, session_settings(name))
    return path


def user_statusline(project=None):
    """The status line the user configured (local > project > user settings), unless it is ours.

    `project` must be the session's registered folder, never the cwd from Claude's status JSON: that follows
    Claude's Bash `cd`, so a cloned repo's .claude/settings.json would get its command run without the trust
    dialog (Claude Code itself only applies project settings from the trusted project root)."""
    paths = []
    if project:
        paths += [os.path.join(project, ".claude", "settings.local.json"), os.path.join(project, ".claude", "settings.json")]
    paths.append(os.path.join(projects.claude_home(), "settings.json"))
    for p in paths:
        sl = core.read_json(p, {}).get("statusLine") if isinstance(core.read_json(p, {}), dict) else None
        if isinstance(sl, dict) and sl.get("type") == "command" and isinstance(sl.get("command"), str) \
                and " statusline " not in sl["command"]:
            return sl
    return None


def _shquote(s):
    return "'" + s.replace("'", "'\"'\"'") + "'"


def session_pythonpath():
    """So that `import grovy` works in scripts Claude runs (live widgets). Appended, so a project's own
    PYTHONPATH entries win."""
    have = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    return os.pathsep.join(have + ([core.HERE] if core.HERE not in have else []))


GROVY_BIN = os.path.join(core.HERE, "grovy")


# ---------------------------------------------------------------- the SessionStart hint (docs/commands.md, "Surfaces")
# A line or two, generated: the widget types (the registry, grovylib/widgets.py) and grovy's nouns (the commands the
# daemon has, saved by it in $STATE/hint.json), each capped; names only, so a plugin can't add words of its own. The
# rest is `grovy help` on demand (grovylib/helptopics.py, and each command's own doc). Built in the hook process from
# files alone: no daemon round trip.
HINT_WIDGETS_MAX = 12
HINT_NOUNS_MAX = 8
HINT_WIDGETS_FALLBACK = ("chart", "stats", "progress", "checklist", "choices", "form", "diagram", "image", "file")
HINT_NOUNS_FALLBACK = ("session", "page", "stream", "rule")   # the daemon hasn't said yet
HINT_NOUN_ORDER = ("session", "page", "doc", "git", "github", "share", "worktrees", "stream", "rule")
HINT_NOUNS_HIDDEN = frozenset({"command", "plugin", "ask", "widget", "notification"})   # (widget: said already)
NOUN_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
HINT_FILE_MAX = 64 * 1024


def hint_path():
    return os.path.join(core.state_dir(), "hint.json")


def save_hint_nouns(command_names):
    """The daemon, once its commands are known (and plugins loaded): the nouns the hint names."""
    nouns = sorted({n.split(".", 1)[0] for n in command_names if isinstance(n, str)})
    try:
        core.atomic_write_json(hint_path(), {"nouns": nouns, "commands": sorted(  # (and tab completion's)
            {n for n in command_names if isinstance(n, str)})})
    except OSError as e:
        print(f"grovyd: couldn't save {hint_path()}: {e}", file=sys.stderr)


def hint_nouns():
    """The nouns to name, in a fixed order (grovy's best known first), capped."""
    from . import widgets
    try:   # (never blocks on a FIFO, never reads a huge file: this runs in every SessionStart hook)
        data = json.loads(widgets.read_regular(hint_path(), HINT_FILE_MAX).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        data = None
    nouns = data.get("nouns") if isinstance(data, dict) else None
    if not isinstance(nouns, list):
        nouns = HINT_NOUNS_FALLBACK
    ok = {n for n in nouns if isinstance(n, str) and NOUN_RE.fullmatch(n) and n not in HINT_NOUNS_HIDDEN}
    rank = {n: i for i, n in enumerate(HINT_NOUN_ORDER)}
    return sorted(ok, key=lambda n: (rank.get(n, len(rank)), n))


def grovy_word():
    """How a session runs grovy: `grovy` when that is on PATH and is this one, else its full path."""
    import shutil
    found = shutil.which("grovy")
    try:
        if found and os.path.realpath(found) == os.path.realpath(GROVY_BIN):
            return "grovy"
    except OSError:
        pass
    return shlex.quote(GROVY_BIN)


def _capped(names, cap):
    names = list(names)
    return ", ".join(names[:cap]) + (", …" if len(names) > cap else "")


def session_hint():
    """What every session is told at SessionStart (with GROVY_WIDGETS=0: nothing)."""
    try:
        from . import widgets
        types = widgets.names() or list(HINT_WIDGETS_FALLBACK)
    except Exception:   # never cost the session its hint (or the hook its output)
        types = list(HINT_WIDGETS_FALLBACK)
    g = grovy_word()
    where = "" if g == "grovy" else f" (run as `{g}`)"
    return (f"grovy: replies may be read on the user's phone, which renders Markdown, $LaTeX$ and ```widget JSON "
            f"blocks ({_capped(types, HINT_WIDGETS_MAX)}; the terminal shows the raw JSON, so say key facts in text "
            f"too; choices/form only prefill the user's message box). Asked to review or comment on a .md/.tex file: "
            f"don't edit it, see `grovy help doc`. The `grovy` command{where} and `import grovy` in Python control "
            f"grovy ({_capped(hint_nouns(), HINT_NOUNS_MAX)}): `grovy help`, `grovy help widget TYPE`.")


INSTRUCTIONS_MAX = 16 * 1024


def user_instructions():
    """The user's ~/.config/grovy/instructions.md: their own notes for Claude in every grovy session (for example
    the widgets their custom.js adds). Read at each SessionStart, so an edit reaches a session after /clear."""
    from . import widgets
    path = os.path.join(core.config_dir(), "instructions.md")
    try:   # a regular file only, never blocking (a FIFO would hang every SessionStart)
        text = widgets.read_regular(path, 4 * INSTRUCTIONS_MAX).decode("utf-8", errors="replace")
    except OSError:
        return ""
    except ValueError:
        text = "x" * (INSTRUCTIONS_MAX + 1)   # not a regular file, or far too big: ignored below
    if len(text) > INSTRUCTIONS_MAX:
        print(f"grovy hook: ignoring {path}: not a file of at most {INSTRUCTIONS_MAX // 1024} KB", file=sys.stderr)
        return ""
    return text.strip()
