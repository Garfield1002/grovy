"""`GET/POST /api/config`: the settings another machine (a gateway's page) may read and change on this daemon.

The remote surface is this explicit allowlist, validated here whatever the caller sent; nothing else is settable (a
key that isn't below is a 400). It is a typed document keyed by setting name, so more settings only add entries.
Never settable remotely, shown at most as a yes/no: the terminal consent, the notify command, the plugins folder,
instructions.md, custom.*, bind/port/TLS/token, the claude command, HOME and the state dir (`grovy setup` on that
machine changes them). The backends are the ones the one-machine screens use (⚙ → Extensions, the Idle sheet, ⚙ →
Model), so both paths always agree. A gateway has no sessions of its own, so its own document has no settings."""
import json
import os
import sys

from . import appearance, core

IDLE_DEFAULT, IDLE_MIN, IDLE_MAX = 30, 1, 1440   # minutes (plugins/idle.py, which keeps the sweep)


def idle_path():
    return os.path.join(core.state_dir(), "plugins", "idle", "config.json")   # = Api.data_dir() of the idle plugin


def load_idle_minutes(path=None):
    """The saved timeout; the default when none was saved; None when the file is there but unusable (the sweep then
    waits rather than fall back to a timeout the user never chose)."""
    try:
        with open(path or idle_path(), encoding="utf-8") as f:
            m = json.load(f)["minutes"]
    except FileNotFoundError:
        return IDLE_DEFAULT
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return m if type(m) is int and IDLE_MIN <= m <= IDLE_MAX else None


def save_idle_minutes(m, path=None):
    """Validated and written (atomically: a sweep never reads half a file). (code, body)."""
    if type(m) is not int or not IDLE_MIN <= m <= IDLE_MAX:
        return 400, {"error": f"minutes must be a whole number from {IDLE_MIN} to {IDLE_MAX}"}
    path = path or idle_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    try:
        core.atomic_write_json(path, {"minutes": m})
    except OSError as e:
        return 500, {"error": f"couldn't save it: {e}"}
    return 200, {"minutes": m}


def _claude():   # not at import: a gateway imports nothing that could start a session
    from . import claude
    return claude


def _models():
    c = _claude()
    return ([{"value": "", "label": "Claude Code's default"}] + [{"value": i, "label": label} for i, label in c.MODELS])


def _set_idle_on(v):
    return appearance.set_extension("idle", v)


def _set_model(v):
    return _claude().set_default_model(v)


# key -> how to describe, read and apply it. `own`: only a daemon with sessions of its own has it.
SETTINGS = {
    "idle.on": {"type": "bool", "label": "Stop idle sessions", "default": False, "own": True,
                "help": "Stops a session that has been idle for the time below (it can be resumed).",
                "get": lambda: "idle" not in appearance.extensions_off(), "set": _set_idle_on},
    "idle.minutes": {"type": "int", "label": "Idle for (minutes)", "default": IDLE_DEFAULT, "min": IDLE_MIN,
                     "max": IDLE_MAX, "own": True,
                     "get": load_idle_minutes,   # None: its file is unusable (the sweep is paused)
                     "set": lambda v: save_idle_minutes(v)},
    "model.default": {"type": "choice", "label": "Default model", "default": "", "own": True, "free": True,
                      "help": "For sessions started from now on on this machine.",
                      "get": lambda: _claude().default_model() or "", "set": _set_model},
}


def get(key):
    """The current value of setting KEY (plugins read it through Api.setting)."""
    return SETTINGS[key]["get"]()


def readonly(trunk_only):
    """What can't be set from another machine, as yes/no only: never a value, a path or a secret."""
    cfg = core.config_dir()
    items = [("terminal", "Terminal access from other machines", core.env("TERMINAL", "off") == "on"),
             ("notify", "Notification command set", bool(core.env("NOTIFY_CMD", ""))),
             ("plugins", "Your own plugins folder present", os.path.isdir(os.path.join(cfg, "plugins"))),
             ("instructions", "instructions.md present", os.path.isfile(os.path.join(cfg, "instructions.md")))]
    return [{"key": k, "label": label, "value": v} for k, label, v in items]


def document(trunk_only):
    out = []
    for key, s in SETTINGS.items():
        if s["own"] and trunk_only:
            continue
        d = {"key": key, **{k: s[k] for k in ("type", "label", "default", "help", "min", "max", "free") if k in s},
             "value": s["get"]()}
        if s["type"] == "choice":
            d["choices"] = _models()
        out.append(d)
    return {"settings": out, "readonly": readonly(trunk_only)}


def _check(s, v):
    t = s["type"]
    if t == "bool":
        return isinstance(v, bool)
    if t == "int":
        return type(v) is int and s["min"] <= v <= s["max"]
    if s.get("free"):   # any valid model name, checked here so a refusal never comes after another key was saved
        return v == "" or (isinstance(v, str) and bool(_claude().MODEL_RE.fullmatch(v)))
    return isinstance(v, str)


def apply(body, trunk_only, src="the API"):
    """POST /api/config {key, value} or {values: {key: value}}: all validated before any is applied
    (a value is never half-checked). A backend can still fail while saving (a disk error) after earlier keys were
    saved: the error is returned and those stay; the page sends one key at a time. Returns (code, body); the body is
    the new document."""
    values = body.get("values") if isinstance(body.get("values"), dict) else (
        {body["key"]: body.get("value")} if isinstance(body.get("key"), str) and "value" in body else None)
    if not values:
        return 400, {"error": "send {key, value} or {values: {...}}"}
    for key, v in values.items():
        s = SETTINGS.get(key)
        if s is None or (s["own"] and trunk_only):
            return 400, {"error": f"{key!r} is not a setting that can be changed here"}
        if not _check(s, v):
            return 400, {"error": f"{key}: not a valid {s['type']}" + (
                f" ({s['min']} to {s['max']})" if s["type"] == "int" else "")}
        if s["type"] == "choice" and not s.get("free") and v not in [c["value"] for c in _models()]:
            return 400, {"error": f"{key}: not one of the choices"}
    for key, v in values.items():
        code, res = SETTINGS[key]["set"](v)
        if code != 200:
            return code, res
        print(f"grovyd: setting {key} = {v!r} (from {src})", file=sys.stderr, flush=True)
    return 200, document(trunk_only)
