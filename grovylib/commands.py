"""The slash commands the phone offers: skills and commands from the project and the user."""
import json
import os
import re

from . import core


CMD_RE = re.compile(r"/([A-Za-z0-9][\w:.-]*)(?:\s|$)")
BUILTIN_COMMANDS = [{"name": "clear", "description": "Start a new conversation (clears context)", "source": "built-in"},
                    {"name": "compact", "description": "Summarize the conversation to free up context",
                     "source": "built-in"},
                    {"name": "goal", "description": "Set a goal; Claude keeps working until it's met "
                     "(/goal clear to stop, /goal alone for status)", "source": "built-in"},
                    {"name": "btw", "description": "Ask a side question, answered from the conversation without "
                     "changing it (off the record)", "source": "built-in"},
                    {"name": "reload-plugins", "description": "Reload plugins, skills and hooks without restarting",
                     "source": "built-in"},
                    {"name": "reload-skills", "description": "Reload skills without restarting", "source": "built-in"}]
# Skills Claude Code ships with: not on disk, so they'd otherwise be refused. Each fires UserPromptSubmit (verified in
# 2.1.332). Not keybindings-help: it is Claude-only (refused locally, no hook). A name this Claude Code lacks just
# prints "Unknown command" with no hook, and ends "unconfirmed" via the reaper.
BUNDLED_SKILLS = {"code-review": "Review the current diff or a PR for bugs", "simplify": "Review changed code for "
                  "reuse and simplification, then fix it", "loop": "Run a prompt on a recurring interval",
                  "run": "Launch the app to see a change working",
                  "fewer-permission-prompts": "Allowlist common read-only commands"}
_cmd_cache = {}
# Claude Code built-ins (and common aliases) that open menus or act outside the conversation.
# Names are compared lowercased. Skills can't shadow these: the phone must never open a built-in menu.
RESERVED_COMMANDS = set("""add-dir agents allowed-tools approved-tools bashes btw bug chrome clear compact config
context continue copy cost doctor effort exit export extra-usage fast feedback fork goal help hooks ide init
install-github-app install-slack-app keybindings login logout mcp memory migrate-installer model new
output-style permissions plan plugin plugins pr-comments privacy-settings quit release-notes reload-plugins
reload-skills remote-env rename reset resume review rewind sandbox security-review settings skills stats status statusline
tasks teleport terminal-setup theme todos upgrade usage vim""".split())

# Built-ins the phone is allowed to send even though they're reserved (reserved so a skill can't shadow them,
# but these produce a conversational effect that works when typed from the phone, unlike menu-openers like /model).
PHONE_SAFE = {"clear", "compact", "goal", "reload-plugins", "reload-skills"}
NO_TURN = {"reload-plugins", "reload-skills"}  # run synchronously and fire no hook: the Enter is the only receipt


def _frontmatter(path):
    meta, body = {}, []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read(8192).splitlines()
    except OSError:
        return meta, ""
    if lines and lines[0].strip() == "---":
        i = 1
        while i < len(lines):
            l = lines[i]
            i += 1
            if l.strip() == "---":
                body = lines[i:]
                break
            k, _, v = l.partition(":")
            v = v.strip()
            if re.fullmatch(r"[>|][+-]?\d?[+-]?", v):  # block scalar: the indented lines that follow
                parts = []
                while i < len(lines) and (not lines[i].strip() or lines[i][:1] in " \t"):
                    parts.append(lines[i].strip())
                    i += 1
                v = " ".join(p for p in parts if p)
            meta[k.strip()] = v.strip('"')
    else:
        body = lines
    return meta, next((l.strip("# ").strip() for l in body if l.strip()), "")


def _json(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _disabled_plugins(home, cwd):
    """Plugins switched off in settings; project and local settings override the user's, as in Claude Code."""
    files = [os.path.join(home, n) for n in ("settings.json", "settings.local.json")]
    if cwd:
        files += [os.path.join(cwd, ".claude", n) for n in ("settings.json", "settings.local.json")]
    state = {}
    for f in files:
        ep = _json(f).get("enabledPlugins")
        if isinstance(ep, dict):
            state.update({k: v for k, v in ep.items() if isinstance(v, bool)})
    return {k for k, v in state.items() if not v}


def _plugin_applies(inst, cwd):
    """Project/local installs only count in that project (or below it); user installs everywhere."""
    if inst.get("scope") not in ("project", "local"):  # user, managed, anything newer: everywhere
        return True
    pp = inst.get("projectPath")
    return bool(cwd and isinstance(pp, str) and os.path.commonpath([os.path.realpath(cwd), os.path.realpath(pp)]) == os.path.realpath(pp))


def _live_root(home, key):
    """Plugins from a local `directory` marketplace are read in place by Claude Code, not from the install cache
    (which goes stale: it keeps the version installed first)."""
    name, _, market = key.partition("@")
    m = _json(os.path.join(home, "plugins", "known_marketplaces.json")).get(market)
    src = m.get("source") if isinstance(m, dict) else None
    loc = m.get("installLocation") if isinstance(m, dict) else None
    if not (isinstance(src, dict) and src.get("source") == "directory" and isinstance(loc, str)):
        return None
    for p in _json(os.path.join(loc, ".claude-plugin", "marketplace.json")).get("plugins") or []:
        if isinstance(p, dict) and p.get("name") == name and isinstance(p.get("source"), str):
            return os.path.normpath(os.path.join(loc, p["source"]))
    return None


def commands_for(cwd):
    """Skills and custom commands Claude Code would offer in this project, plus /clear and /compact.
    Cached briefly; read from the same places Claude Code reads them."""
    hit = _cmd_cache.get(cwd)
    if hit and core.now() - hit[0] < 30:
        return hit[1]
    import glob
    home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    found = {n: {"name": n, "description": d, "source": "bundled"} for n, d in BUNDLED_SKILLS.items()}

    def add(name, desc, source):
        if name.lower() in RESERVED_COMMANDS:  # a repo's SKILL.md named "model"/"Model" must not unlock /model
            return
        taken = found.get(name, {}).get("source") not in (None, "bundled")  # first on-disk one wins; it beats a bundled one
        if name and re.fullmatch(r"[A-Za-z0-9][\w:.-]*", name) and not taken:
            found[name] = {"name": name, "description": desc[:140], "source": source}

    roots = [(os.path.join(cwd, ".claude"), "project")] if cwd else []
    roots.append((home, "user"))
    for root, source in roots:
        for f in sorted(glob.glob(os.path.join(glob.escape(root), "skills", "*", "SKILL.md"))):
            meta, first = _frontmatter(f)
            add(meta.get("name") or os.path.basename(os.path.dirname(f)), meta.get("description") or first, source)
        cdir = os.path.join(root, "commands")
        for f in sorted(glob.glob(os.path.join(glob.escape(cdir), "**", "*.md"), recursive=True)):
            meta, first = _frontmatter(f)
            rel = os.path.relpath(f, cdir)[:-3].replace(os.sep, ":")
            add(rel, meta.get("description") or first, source)
    for f in sorted(glob.glob(os.path.join(glob.escape(home), "skills", "synced", "*", "*", "SKILL.md"))):
        meta, first = _frontmatter(f)  # claude.ai-synced skills are invoked with this prefix
        add("anthropic-skills:" + (meta.get("name") or os.path.basename(os.path.dirname(f))),
            meta.get("description") or first, "synced")
    try:  # installed plugins: skills and commands are invoked as plugin:name
        with open(os.path.join(home, "plugins", "installed_plugins.json")) as f:
            installed = json.load(f)["plugins"]
    except (OSError, ValueError, KeyError, TypeError):
        installed = {}
    off = _disabled_plugins(home, cwd)
    for key, installs in installed.items():
        if key in off:
            continue
        if isinstance(installs, dict):  # older file format: one install per plugin
            installs = [installs]
        installs = [i for i in installs if isinstance(i, dict)] if isinstance(installs, list) else []
        installs.sort(key=lambda i: {"local": 0, "project": 1}.get(i.get("scope"), 2))  # most specific wins
        for inst in installs:
            root = _live_root(home, key) or inst.get("installPath")
            if not isinstance(root, str) or not _plugin_applies(inst, cwd):
                continue
            plugin = key.split("@")[0]
            pat = [("skills", "*", "SKILL.md"), ("commands", "**", "*.md")]
            for sub, mid, leaf in pat:
                base = os.path.join(root, sub)
                for f in sorted(glob.glob(os.path.join(glob.escape(base), mid, leaf), recursive=True)):
                    meta, first = _frontmatter(f)
                    rel = os.path.relpath(f, base)
                    n = (meta.get("name") or os.path.dirname(rel)) if sub == "skills" else rel[:-3]  # commands: by path
                    add(plugin + ":" + n.replace(os.sep, ":"), meta.get("description") or first, "plugin")
            break  # one install per plugin
    out = BUILTIN_COMMANDS + sorted(found.values(), key=lambda c: c["name"])
    _cmd_cache[cwd] = (core.now(), out)
    return out
