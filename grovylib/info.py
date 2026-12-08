"""`GET /api/info`: what this daemon is and has, for the machine that talks to it (a hub's Machines list and its
version-skew warning). Read-only and secret-free: names and booleans only, never paths, tokens or env values."""
import os
import socket

from . import appearance, core, plugins

FEATURES = ["sdk-settings", "sdk-sessions"]   # (sdk-sessions: POST /api/sessions takes `kind`) what a hub may rely on beyond the API number (a daemon without the key has none)
API = 1   # bumped when a route or field a hub depends on changes incompatibly; a daemon without /api/info is api 0


def info(store, extensions, trunk_only, graft=False):
    """`extensions`: the names of the page extensions this daemon ships."""
    host = store.plugins
    user = os.path.join(core.config_dir(), "plugins")
    off = set(appearance.extensions_off())

    def builtin(n):   # a user's plugin of the same name replaces the built-in one (a gateway never loads the user's)
        return os.path.exists(os.path.join(plugins.BUILTIN_DIR, n + ".py")) and (trunk_only or not os.path.exists(os.path.join(user, n + ".py")))

    return {"api": API, "version": core.version(), "role": "trunk-only" if trunk_only else "graft" if graft else "trunk",
            "host": socket.gethostname().split(".")[0],
            "plugins": [{"name": n, "builtin": builtin(n)} for n in (host.loaded if host else [])],
            "plugins_failed": sorted(host.failed) if host else [],
            "extensions": [{"name": n, "on": n not in off} for n in extensions],
            "terminal": core.env("TERMINAL", "off") == "on",
            "features": FEATURES, "plugins_loading": host is None}   # just started: the hub asks again (grovyd publishes once they're loaded)
