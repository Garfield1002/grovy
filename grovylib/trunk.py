"""The store of a trunk-only daemon (GROVY_TRUNK_ONLY=1): no sessions of its own, only other machines' (peers.py).

It stands in for Store with just what Peers, the push plugin and the HTTP layer touch: the subscribers of the live
stream, and the notifications peers send up. It imports no module that could start a session (store, sessions, manage,
tmuxctl, claude...): there is nothing here to reach, whatever is asked of the daemon. `refuse()` is the one answer
every local-session route gives.
"""
import json
import threading

from . import core

REFUSED = "this is a trunk-only grovy: it has no sessions of its own (start them on a connected machine)"


def refuse():
    return 403, {"error": REFUSED}


class TrunkStore:
    def __init__(self, sdir, notifier=None):
        self.dir, self.notifier = sdir, notifier
        self.lock = threading.RLock()
        self.subscribers = set()
        self.sessions = {}      # always empty: callers that look a session up by name just don't find one
        self.plugins = None     # plugins.Plugins, only push and unread (grovyd.load_plugins)
        self.peers = None       # peers.Peers

    def publish(self, name=None):
        msg = json.dumps({"session": name, "ts": core.now()})
        for q in list(self.subscribers):
            q.append(msg)
            q.wake.set()

    def _notify(self, name, kind, text):   # as Store._notify: the hub's own event stream, notifier and plugins (push)
        msg = None
        for q in list(self.subscribers):
            if getattr(q, "notify", False):
                msg = msg or json.dumps({"notify": {"session": name, "kind": kind, "text": str(text)[:300]}})
                q.append(msg)
                q.wake.set()
        if self.notifier:
            self.notifier.send(name, kind, text)
        if self.plugins:
            self.plugins.emit("notify", name, kind, text)

    def list_sessions(self, warm=True):
        return []

    def list_pages(self, session=None):
        return []

    def shared_page_html(self, token):
        return None
