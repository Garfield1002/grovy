"""The slash commands the phone offers: skills and commands from the project and the user."""
import json
import os
import re

from . import accounts, core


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

# What an SDK session's runner lists (headless claude's own `commands`) is what the phone may send. These are not
# available to it, or not that way: an unknown /x would reach the model as plain text, so the phone says no, and where
# grovy has the same thing it says where. (Compared lowercased.)
SDK_REFUSED = {
    "resume": "Use Continue a conversation when you start a session.",
    "continue": "Use Continue a conversation when you start a session.",
    "rewind": "Use Rewind (the session's menu).",
    "fork": "Use Rewind (the session's menu) to branch from a message.",
    "exit": "Use Kill in the session's menu.", "quit": "Use Kill in the session's menu.",
    "export": "Use Share on a reply, or the transcript.",
    "rename": "Use Rename in the session's menu (/rename would only rename Claude's own conversation title).",
    "permissions": "Edit the permission rules in your settings.json.", "allowed-tools": "Edit your settings.json.",
    "approved-tools": "Edit your settings.json.", "hooks": "Edit the hooks in your settings.json.",
    "memory": "Edit the CLAUDE.md files.", "add-dir": "Start the session in the folder you want, or edit settings.json.",
    "plugin": "Run claude in a terminal to manage plugins.", "plugins": "Run claude in a terminal to manage plugins.",
    "login": "Run claude in a terminal to sign in.", "logout": "Run claude in a terminal to sign out.",
    "status": "Tap the context bar for the session's status.", "cost": "/usage shows the usage and cost.",
    "theme": "Pick the theme in grovy's settings.", "vim": "That is for the terminal.",
    "statusline": "That is for the terminal.", "terminal-setup": "That is for the terminal.",
    "ide": "That is for the terminal.", "keybindings": "That is for the terminal.",
    "btw": "Type /btw in the message box: grovy answers it without changing the conversation."}

def sdk_commands(listed):
    """What the phone's picker shows for an SDK session: what claude lists, minus what the phone refuses (the list
    is sorted by name; built-ins and skills are one list there), plus /btw, which grovy answers itself."""
    out = [{"name": c["name"], "description": c["description"], "hint": c.get("hint") or "", "source": "claude"}
           for c in listed if c["name"].lower() not in SDK_REFUSED]
    return [c for c in BUILTIN_COMMANDS if c["name"] == "btw"] + sorted(out, key=lambda c: c["name"])


_BLOCK = re.compile(r"[>|][+-]?\d?[+-]?")


def _frontmatter(path):
    """(meta, first body line). Indented lines after a key belong to its value (block scalars, plain continuations,
    nested maps), never to a new key; the value is those lines joined on one line."""
    meta, body = {}, []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read(8192).splitlines()
    except OSError:
        return meta, ""
    if lines and lines[0].strip() == "---":
        key, parts = None, []
        for i, l in enumerate(lines[1:], 1):
            if l.strip() == "---":
                body = lines[i + 1:]
                break
            if not l.strip() or l[0] in " \t":
                parts.append(l.strip())
                continue
            if key is not None:
                meta[key] = " ".join(p for p in parts if p).strip('"')
            k, _, v = l.partition(":")
            key, v = k.strip(), v.strip()
            parts = [] if _BLOCK.fullmatch(v) else [v]
        if key is not None:
            meta[key] = " ".join(p for p in parts if p).strip('"')
    else:
        body = lines
    return meta, next((l.strip("# ").strip() for l in body if l.strip()), "")


def _json(path):
    """The parsed file; {} if it doesn't exist; None if it exists but can't be read or isn't an object."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _enabled_plugins(home, dirs):
    """enabledPlugins merged over the user's and the projects' settings (later wins, as in Claude Code), or None if
    a settings file can't be read: then nothing is known, and no plugin is offered."""
    files = [os.path.join(home, n) for n in ("settings.json", "settings.local.json")]
    files += [os.path.join(d, ".claude", n) for d in dirs if d for n in ("settings.json", "settings.local.json")]
    state = {}
    for f in files:
        d = _json(f)
        if d is None:
            return None
        ep = d.get("enabledPlugins")
        if isinstance(ep, dict):
            state.update({k: v for k, v in ep.items() if isinstance(v, bool)})
    return state


def _plugin_applies(inst, cwd):
    """Project/local installs only count in that project (or below it); user installs everywhere."""
    if inst.get("scope") not in ("project", "local"):  # user, managed, anything newer: everywhere
        return True
    pp = inst.get("projectPath")
    if not (cwd and isinstance(pp, str) and os.path.isabs(pp)):
        return False
    pp, cwd = os.path.realpath(pp), os.path.realpath(cwd)
    return os.path.commonpath([cwd, pp]) == pp


def _live_root(home, key):
    """Plugins from a local `directory` marketplace are read in place by Claude Code, not from the install cache
    (which goes stale: it keeps the version installed first). None if it isn't one, or the directory is gone."""
    name, _, market = key.partition("@")
    ms = _json(os.path.join(home, "plugins", "known_marketplaces.json")) or {}
    m = ms.get(market)
    src = m.get("source") if isinstance(m, dict) else None
    loc = m.get("installLocation") if isinstance(m, dict) else None
    if not (isinstance(src, dict) and src.get("source") == "directory" and isinstance(loc, str)):
        return None
    loc = os.path.realpath(loc)
    for p in (_json(os.path.join(loc, ".claude-plugin", "marketplace.json")) or {}).get("plugins") or []:
        if isinstance(p, dict) and p.get("name") == name and isinstance(p.get("source"), str):
            root = os.path.realpath(os.path.join(loc, p["source"]))
            # ponytail: metadata.pluginRoot is not honoured; such a plugin falls back to its install cache
            if os.path.isdir(root) and os.path.commonpath([loc, root]) == loc:
                return root
    return None


def _plugin_commands(home, cwd, add):
    """Skills and commands of the installed, enabled plugins, as plugin:name. Never raises: a broken plugin file
    must not take /clear and the other commands down with it."""
    import glob
    installed = (_json(os.path.join(home, "plugins", "installed_plugins.json")) or {}).get("plugins")
    for key, installs in (installed.items() if isinstance(installed, dict) else []):
        try:
            if isinstance(installs, dict):  # older file format: one install per plugin
                installs = [installs]
            installs = [i for i in installs if isinstance(i, dict)] if isinstance(installs, list) else []
            installs.sort(key=lambda i: {"local": 0, "project": 1}.get(i.get("scope"), 2))  # most specific wins
            for inst in installs:
                if not _plugin_applies(inst, cwd):
                    continue
                pp = inst.get("projectPath") if inst.get("scope") in ("project", "local") else None
                state = _enabled_plugins(home, [pp, cwd])
                root = _live_root(home, key) or inst.get("installPath")
                if not isinstance(root, str) or not state or state.get(key) is not True:
                    break  # not explicitly enabled (or settings unreadable): unknown, so not offered
                plugin = key.split("@")[0]
                for sub, mid, leaf in [("skills", "*", "SKILL.md"), ("commands", "**", "*.md")]:
                    base = os.path.join(root, sub)
                    for f in sorted(glob.glob(os.path.join(glob.escape(base), mid, leaf), recursive=True)):
                        meta, first = _frontmatter(f)
                        rel = os.path.relpath(f, base)
                        n = (meta.get("name") or os.path.dirname(rel)) if sub == "skills" else rel[:-3]  # commands: by path
                        add(plugin + ":" + n.replace(os.sep, ":"), meta.get("description") or first, "plugin")
                break  # one install per plugin
        except Exception:  # noqa: BLE001
            continue


def commands_for(cwd, profile=None):
    """Skills and custom commands Claude Code would offer in this project, plus /clear and /compact.
    Cached briefly; read from the same places Claude Code reads them."""
    try:
        home = accounts.directory(profile)
    except ValueError:
        return []
    hit = _cmd_cache.get((cwd, home))
    if hit and core.now() - hit[0] < 30:
        return hit[1]
    import glob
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
    _plugin_commands(home, cwd, add)  # invoked as plugin:name
    out = BUILTIN_COMMANDS + sorted(found.values(), key=lambda c: c["name"])
    _cmd_cache[cwd, home] = (core.now(), out)
    return out
