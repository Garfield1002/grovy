"""Sending the open session's page only what changed since the answer it holds (`GET /api/sessions/NAME?have=TAG`).

Events and prompts are nearly all of a session's answer, and nearly all of them are the same a second later. An id isn't
enough to tell: a live card or a prompt changes in place, and a long turn's old steps go. So each item is fingerprinted,
and the page gets the changed ones, the ids of all of them in order, and a tag naming what it then holds.
"""
import collections
import hashlib
import json
import threading

LISTS = ("events", "prompts")
KEEP = 64   # answers remembered (their fingerprints only), over all sessions and phones; a forgotten one is sent whole
ITEMS_MAX = 2000   # above any session of grovy's own (600 events, 30 prompts): a peer's endless list isn't remembered

_lock = threading.Lock()
_seen = collections.OrderedDict()   # (session name, tag) -> {list: {id: fingerprint}}, least recently used first


def _prints(items):
    """{id: fingerprint}, or None if ids repeat (they can't then say what goes where)."""
    out = {i["id"]: hashlib.blake2b(json.dumps(i).encode(), digest_size=12).digest() for i in items}
    return out if len(out) == len(items) else None


def answer(detail, have):
    """The session `detail` for a page holding the answer tagged `have`: whole, plus its `tag`, if that one isn't known
    ("" when the page has none yet; no tag for a list too long to remember). Else `events` and `prompts` hold only what changed, and `delta` all their ids."""
    if sum(len(detail[k]) for k in LISTS) > ITEMS_MAX:
        return detail
    prints = {k: _prints(detail[k]) for k in LISTS}
    if None in prints.values():
        return detail
    name = detail["session"]["name"]
    tag = hashlib.blake2b(repr([(k, list(prints[k].items())) for k in LISTS]).encode(), digest_size=12).hexdigest()
    with _lock:
        old = _seen.get((name, have))
        if old is not None:
            _seen.move_to_end((name, have))
        _seen[name, tag] = prints
        _seen.move_to_end((name, tag))
        while len(_seen) > KEEP:
            _seen.popitem(last=False)
    if old is None:
        return dict(detail, tag=tag)
    changed = {k: [i for i in detail[k] if old[k].get(i["id"]) != prints[k][i["id"]]] for k in LISTS}
    return dict(detail, **changed, tag=tag, delta={k: list(prints[k]) for k in LISTS})
