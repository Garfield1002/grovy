"""Commands, watches and handles across machines (docs/commands.md §8; DESIGN.md "Commands on other machines").

The hub (grovylib/peers.py) forwards a command to another machine's grovyd when its arguments name something there:

    session.stop {"session": "pc:t1"}        -> pc: POST /api/peer/cmd/session.stop {"session": "t1"}
    command.list {} with machine "pc"        -> pc: POST /api/peer/cmd/command.list {}

`grovy:session` and `grovy:page` arguments route by their `MACHINE:` prefix; a command without such an argument
takes `machine` beside its arguments (HTTP `?machine=`, socket `"machine"`, CLI `--machine`, Python `machine=`).
Arguments naming two machines (this one included) are `invalid`; a machine that doesn't answer is `unavailable`.
The result comes back with the prefix put back (`session`, `was`, `page`, `prompt`, a page's `id`, `pages`' keys, session
summaries' `name`), and every handle in it replaced by a hub handle standing for it (Handles below): a peer's
handle ids never reach the caller.

Authority, checked on both sides and never amplified: the hub checks the caller's grants first (never-grantable and
user-only included), then sends the caller's principal in `X-Grovy-Principal`, attested by the hub (only the hub
holds the peer's token): `user`, or `HUB/PRINCIPAL` (`hub/session:abc`, `hub/local`, `hub/plugin:git`,
`hub/rule:ID`). The peer runs a `user` call as the user and anything else as `peer:HUB/PRINCIPAL`: its grants.json's
`"peers"` section for that id (or for HUB), else its session defaults, never a user-only or never-grantable command,
and never asking (the peer's phone isn't the one the caller is watching). Everything goes to `/api/peer/...` routes,
which a grovyd from before this doesn't have: an older peer answers 404, so a call that isn't the user's can never
run there as the user.
"""
import http.client
import json
import re
import secrets
import socket
import threading
import time
from urllib.parse import quote, urlencode

from . import core, grants, objects, peers, registry
from .registry import CmdError

HEADER = "X-Grovy-Principal"
ROUTED = frozenset({"grovy:session", "grovy:page", "grovy:prompt"})   # domain types whose values say their machine
HUB_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")
PRINCIPAL_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,159}(@[A-Za-z][A-Za-z0-9_.:-]{0,159})?")
PROXY_MAX = 10000          # hub handles standing for one peer's handles, at most (that peer's oldest go first)
WATCH_LINE_MAX = 16 << 20  # one watch message from a peer, at most
OLDER = "its grovy is older: it doesn't take commands from another machine (update grovy there)"


def hub_name():
    """This machine's name in the principals it sends (`hub/session:abc`): its short host name."""
    n = re.sub(r"[^a-z0-9_.-]", "-", socket.gethostname().split(".")[0].lower()).strip("-.")[:63]
    return n if HUB_RE.fullmatch(n) else "hub"


def principal_id(caller):
    """`user`, `session:NAME`, `local`, `plugin:NAME`; a rule `rule:ID@CREATOR` (its creator's id: the peer applies
    the creator's grants to it too, so a rule can't hide who made it)."""
    if caller.is_user:
        return "user"
    if caller.principal == "session":
        return f"session:{caller.session}"
    if getattr(caller, "rule", None) is not None:
        c = caller.creator
        return f"rule:{caller.rule}@" + (principal_id(c) if c is not None and c.rule is None else "unknown")
    return str(caller.principal)


def header_for(caller):
    """What the hub attests about `caller` to a peer."""
    p = principal_id(caller)
    return "user" if p == "user" else f"{hub_name()}/{p}"


def caller_from_header(value):
    """On the peer: the Caller a hub's X-Grovy-Principal names. Raises ValueError for a malformed one."""
    if value == "user":
        return registry.Caller.user()
    hub, sep, p = (value or "").partition("/")
    if not sep or not HUB_RE.fullmatch(hub) or not PRINCIPAL_RE.fullmatch(p) or p == "user":
        raise ValueError(f"{HEADER}: user, or HUB/PRINCIPAL")
    return registry.Caller("peer:" + value, via="peer")


def _clean(text, n=2000):
    """A peer's text for a message: no control characters (it may reach a terminal)."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(text))[:n]


# ------------------------------------------------------------------ hub handles for a peer's handles
class Proxy:
    __slots__ = ("id", "peer", "kind", "rid", "origin", "expires")


class Handles:
    """Hub handles (32 hex digits, like the hub's own) standing for handles a peer gave: the caller never sees a
    peer's ids. Each records its origin (who got it, with what command, on what, and the remote id): every use checks
    on the hub that the origin is still allowed, then the peer checks its own. In memory only (lost on a restart);
    kept as long as the hub's own handles are (objects.TTL after their last use)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.by_id, self.by_key, self.count = {}, {}, {}   # count: how many each peer has

    def new(self, peer, kind, rid, origin):
        key = (peer, kind, rid, json.dumps(origin.get("caller"), sort_keys=True))
        now = time.time()
        with self.lock:
            hid = self.by_key.get(key)
            if hid and hid in self.by_id:
                self.by_id[hid].expires = now + objects.TTL
                return hid
            if self.count.get(peer, 0) >= PROXY_MAX:   # per peer: one machine's flood never evicts another's
                mine = [x for x in self.by_id.values() if x.peer == peer]
                for old in sorted(mine, key=lambda x: x.expires)[:len(mine) - PROXY_MAX + 1]:
                    self._drop(old)
            px = Proxy()
            px.id, px.peer, px.kind, px.rid, px.expires = secrets.token_hex(16), peer, kind, rid, now + objects.TTL
            px.origin = dict(origin, remote={"machine": peer, "id": rid})
            self.by_id[px.id], self.by_key[key] = px, px.id
            self.count[peer] = self.count.get(peer, 0) + 1
            return px.id

    def _drop(self, px):
        if self.by_id.pop(px.id, None) is not None:
            self.count[px.peer] -= 1
        for k in [k for k, v in self.by_key.items() if v == px.id]:
            del self.by_key[k]

    def get(self, hid):
        if not isinstance(hid, str) or not core.ID_RE.fullmatch(hid):
            return None
        now = time.time()
        with self.lock:
            px = self.by_id.get(hid)
            if px is None:
                return None
            if px.expires < now:
                self._drop(px)
                return None
            px.expires = now + objects.TTL
            return px


def check_origin(store, px):
    """A hub handle for a peer's is used: its origin must still be allowed here (the peer checks its own)."""
    org = px.origin
    d = store.registry.authorize(store, objects.caller_from(org.get("caller")), org.get("command") or "?",
                                 [tuple(r) for r in org.get("resources") or []])
    if d != "allow":
        raise CmdError("denied", f"{org.get('command')}: no longer allowed for whoever made this handle")


def proxy(store, v):
    """The Proxy a hub handle (or its id) names, or None (not one of a peer's)."""
    ps = _peers(store)
    if ps is None:
        return None
    return ps.handles.get(objects.handle_id(v))


# ------------------------------------------------------------------ routing
def _walk(sch, v, fn):
    """`v` with every string at a domain-type reference of schema `sch` passed through fn(ref, value)."""
    if not isinstance(sch, dict):
        return v
    ref = sch.get("$ref")
    if isinstance(ref, str) and isinstance(v, str):
        return fn(ref, v)
    if isinstance(v, dict):
        props = sch.get("properties") if isinstance(sch.get("properties"), dict) else {}
        alts = [a for a in sch.get("oneOf") or [] if isinstance(a, dict)]
        for a in alts:   # a tagged oneOf: the alternative whose constants this value has
            ap = a.get("properties") or {}
            if all(not isinstance(s, dict) or "const" not in s or v.get(k) == s["const"] for k, s in ap.items()):
                props = ap
                break
        return {k: _walk(props.get(k), x, fn) for k, x in v.items()}
    if isinstance(v, list):
        pre = sch.get("prefixItems") or []
        return [_walk(pre[i] if i < len(pre) else sch.get("items"), x, fn) for i, x in enumerate(v)]
    return v


def _peers(store):
    ps = getattr(store, "peers", None)
    return ps if isinstance(ps, peers.Peers) else None


def route(store, name, args, machine=None):
    """Where a call goes: None for this machine, else (Peer, the arguments for it, the resources the hub's grants
    see, [Proxy used]). Raises CmdError: a machine that isn't configured, arguments naming two machines."""
    ps = _peers(store)
    if machine is not None:
        if not isinstance(machine, str) or not peers.valid_peer(machine):
            raise CmdError("invalid", "machine: a machine's name (grovy peer ls)")
        if not ps or ps.get(machine) is None:
            raise CmdError("not_found", f"no machine named {machine!r} (see `grovy peer ls`)")
    elif not ps:
        return None   # without peers.json nothing changes
    from . import corecmds
    cmd = store.registry.get(name) if isinstance(name, str) else None
    claims, resources, used = set(), [], []

    def fn(ref, v):
        if ref in ("grovy:stream", "grovy:promise"):   # a hub handle standing for a peer's: there
            px = ps.handles.get(v) if ps else None
            if px is None:
                return v
            claims.add(px.peer)
            used.append(px)
            resources.append((ref, v))
            return px.rid
        if ref not in ROUTED:
            return v
        got = peers.split(v)
        if got is not None:
            claims.add(got[0])
            resources.append((ref, v))
            return got[1]
        if machine is None or v == "self" or v.startswith("self/"):
            claims.add("")   # this machine's (self: the calling session, here)
            return v
        resources.append((ref, peers.join(machine, v)))
        return v
    new = args
    if cmd is not None and isinstance(args, dict) and not (machine is None and name in corecmds.PEER_OK):
        new = _walk(cmd.args, args, fn)
    if machine is not None:
        claims.add(machine)
    if not claims - {""}:
        return None
    if len(claims) > 1:
        shown = ", ".join(sorted(c or "this machine" for c in claims))
        raise CmdError("invalid", f"{name}: its arguments name more than one machine ({shown}): one call runs on "
                                  "one machine (a script can make one call on each)")
    m = next(iter(claims))
    p = ps.get(m) if ps else None
    if p is None:
        raise CmdError("not_found", f"no machine named {m!r} (see `grovy peer ls`)")
    # A rule on the machine (`stream.get(pc)`) binds a call routed there by a handle as well as one naming pc:x: when no
    # resource names the machine already (pc:x), it is added. Only then: an allow-list (`session.get(pc:*)`, defaults
    # off) would otherwise see a bare `pc` it doesn't allow beside the pc:x it does.
    if not any(r == "grovy:machine" and v == m or isinstance(v, str) and (peers.split(v) or ("",))[0] == m
               for r, v in resources):
        resources.append(("grovy:machine", m))
    return p, new, resources, used


def forwarded(caller):
    """Whether `caller` (or whoever's authority it acts on: a rule's creator, and so on) came from another machine."""
    seen = 0
    while caller is not None and seen < 8:
        if str(caller.principal).startswith("peer:"):
            return True
        caller, seen = getattr(caller, "creator", None), seen + 1
    return caller is not None   # (a chain that long: treat it as forwarded)


def _not_again(caller):
    """The link is one way: a call another machine forwarded here isn't forwarded on (only the user's could be),
    nor is one made on such a caller's authority (a rule it made)."""
    if forwarded(caller):
        raise CmdError("denied", "a call from another machine isn't forwarded to a third")


BODY_MAX = 256 * 1024   # what a peer's grovyd reads of a request body (grovyd.MAX_BODY)


def _send(p, path, body, caller, timeout):
    """POST to a peer as `caller`: (status, dict). Raises CmdError: `unavailable` when it couldn't be reached (nothing
    ran there), `failed` when it was sent but no answer came in time (it may have run: never a reason to retry
    blindly)."""
    data = json.dumps(body).encode()
    if len(data) > BODY_MAX:   # the peer refuses it unread: say so here, never "sent, no answer: it may have run"
        raise CmdError("invalid", f"{p.name}: this call's arguments are {len(data) >> 10} KB, more than another machine "
                                  f"takes in one call ({BODY_MAX >> 10} KB): send it in smaller parts")
    try:
        c = p.connection(timeout)
        c.connect()
    except (OSError, http.client.HTTPException) as e:
        raise CmdError("unavailable", p.unreachable(e)) from None
    try:
        try:
            c.request("POST", path, body=data,
                      headers=p.headers({HEADER: header_for(caller), "Content-Type": "application/json"}))
            r = c.getresponse()
            raw = r.read(peers.ANSWER_MAX + 1)
        except (OSError, http.client.HTTPException) as e:
            raise CmdError("failed", f"{p.name}: sent, but no answer came ({peers.reason(e, p.name)}): it may have "
                                     f"run on {p.name}; check before trying again") from None
    finally:
        c.close()
    p.seen()
    if len(raw) > peers.ANSWER_MAX:
        raise CmdError("failed", f"{p.name} answered with more than {peers.ANSWER_MAX >> 20} MB")
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        obj = None
    if not isinstance(obj, dict):
        raise CmdError("failed", f"{p.name} answered something that isn't grovy's API (HTTP {r.status})")
    if r.status == 401:
        return 502, {"error": p.login_refused()}
    return r.status, obj


def deadline(caller):
    """When the whole forwarded call must be over (monotonic): what the caller said it waits (less a second, so the
    hub answers first: grovyd's socket `cmd` already took it off), else the usual. Every step (the resolve, an ask on
    the phone, the call itself) gets what is left of it, never the whole again."""
    w = getattr(caller, "wait", None)
    t = float(w) if isinstance(w, (int, float)) and not isinstance(w, bool) and w > 0 else peers.REQUEST_TIMEOUT
    return time.monotonic() + t


def _left(end, p, args=None):
    """Seconds left before `end`, plus a `wait` the command was asked to do. Raises CmdError when nothing is left
    (before anything was sent: nothing ran there)."""
    t = end - time.monotonic()
    if t <= 0.05:
        raise CmdError("unavailable", f"{p.name}: no time was left to ask it (nothing ran there): wait longer "
                                      "(--timeout, timeout=)")
    wait = (args or {}).get("wait") if isinstance(args, dict) else None
    if isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait > 0:
        t += min(float(wait), 3600.0)
    return t


def _clear_within(reg, store, caller, name, resources, call, end, p, **kw):
    """registry._clear, an ask on the phone waiting only for what is left of the deadline."""
    old = caller.wait
    caller.wait = max(1.0, end - time.monotonic())
    try:
        reg._clear(store, caller, name, resources, call, call.args, **kw)
    finally:
        caller.wait = old


def resolve(store, p, name, args, caller, resources, end=None, info=None, need=False):
    """Ask the peer what the call's arguments name, canonically (a renamed session's old name, a page by id or by
    SESSION/NAME), so the hub's grants decide on what it really is: (resources, {(type, value): grant names}).
    The user is never subject to grants: no round trip for them. `info` (a dict) gets the peer's own decision for
    the caller ("decision": [allow|ask|deny, why]; absent from an older peer); `need`: ask even when nothing in the
    arguments names something there (only for that decision)."""
    if caller.is_user or not (need or any(ref in ROUTED for ref, _ in resources)):
        return resources, {}
    code, obj = _send(p, f"/api/peer/resolve/{quote(name)}", args or {}, caller,
                      _left(deadline(caller) if end is None else end, p))
    got = obj.get("result") if code == 200 else None
    if not isinstance(got, list):
        raise _error(p, code, obj)
    if info is not None and obj.get("other_session") in grants.OTHER_SESSION_ASKS:
        info["other_session"] = obj["other_session"]
    d = obj.get("decision")
    if info is not None and isinstance(d, list) and len(d) == 2 and d[0] in ("allow", "ask", "deny"):
        info["decision"] = (d[0], _clean(d[1], 500))
    if info is not None and isinstance(obj.get("versions"), dict):
        info["versions"] = (got, obj["versions"])
    out, names = [(ref, v) for ref, v in resources if ref not in ROUTED], {}
    for x in got:
        if not (isinstance(x, list) and len(x) == 3 and x[0] in ROUTED and isinstance(x[1], str)
                and isinstance(x[2], list)):
            continue
        v = peers.join(p.name, x[1])
        out.append((x[0], v))
        names[(x[0], v)] = [peers.join(p.name, n) for n in x[2] if isinstance(n, str)]
    return out, names


def _unknown(versions):
    return any(v == {"unknown": True} for v in versions.values())


def typed_deny(reg, store, caller, name, args, resources):
    """A grant that denies the call as the caller typed it denies it whatever that resolves to there."""
    d, why = reg.decide(store, caller, name, resources, registry.Call(store, name, args or {}, caller))
    if d == "deny":
        raise CmdError("denied", f"{name}: not allowed for {caller.describe()} ({why})")


def _error(p, code, obj):
    """A peer's refusal as a CmdError."""
    err = obj.get("error")
    if isinstance(err, dict):
        c = err.get("code") if err.get("code") in registry.ERRORS else "failed"
        data = err.get("data")
        try:
            json.dumps(data)
        except (TypeError, ValueError):
            data = None
        return CmdError(c, f"{p.name}: {_clean(err.get('message') or '')}", data)
    if code == 404:   # a route it doesn't have: a grovyd from before commands crossed machines
        return CmdError("not_found", f"{p.name}: {OLDER}", {"machine": p.name, "older": True})
    if code == 502 or code == 401:
        return CmdError("unavailable", _clean(err) if isinstance(err, str) else f"{p.name} refused this grovy")
    return CmdError(registry.STATUS_CODE.get(code, "failed"),
                    f"{p.name}: {_clean(err)}" if isinstance(err, str) else f"{p.name} answered HTTP {code}")


def forward(reg, store, name, args, caller, machine=None, ask=True, no_ask=None):
    """Run a call on the machine its arguments name: (True, result), or (False, None) when it is this machine's.
    Raises CmdError."""
    end = deadline(caller)
    r = route(store, name, args, machine)
    if r is None:
        return False, None
    p, new, resources, used = r
    cmd = refusal(reg, name, args, caller)
    for px in used:
        check_origin(store, px)
    typed_deny(reg, store, caller, name, args, resources)
    return _forward(reg, store, name, args, caller, p, new, resources, cmd, end, ask, no_ask)


def refusal(reg, name, args, caller):
    """What forward refuses before any grant is read (raises CmdError): a caller forwarded here, a command only you
    may run (or one of its arguments), one never forwarded, one with your full power. search.Checker decides
    another machine's hits with it too. Returns the command here of that name (None: this machine has none)."""
    _not_again(caller)
    cmd = reg.get(name) if isinstance(name, str) else None
    if not isinstance(name, str) or not registry.NAME_RE.fullmatch(name):
        raise CmdError("invalid", "a command's name: noun.verb")
    if not caller.is_user and ((cmd is not None and cmd.user_only) or name in grants.NEVER):
        raise CmdError("denied", f"{name} is yours alone: it can only be run from the phone")
    if not caller.is_user and name in grants.NOT_FORWARDED:   # the peer always refuses it: never ask the user first
        raise CmdError("denied", f"{name} can't be called on another machine (it would start, drive or act there later "
                                 "on its own): only you can, from the phone")
    if not caller.is_user and cmd is not None and cmd.full_power:   # the peer refuses it too (grants.FULL_POWER)
        raise CmdError("denied", f"{name} can't be called on another machine but by you: it has your full power there")
    if args is not None and not isinstance(args, dict):
        raise CmdError("invalid", f"{name}: arguments are one JSON object of named fields")
    if not caller.is_user and cmd is not None and cmd.user_only_args and args:   # as registry.call does
        given = [k for k in cmd.user_only_args if args.get(k) not in (None, False)]
        if given:
            raise CmdError("denied", f"{name} {given[0]} is yours alone: it can only be given on the phone")
    return cmd


def _forward(reg, store, name, args, caller, p, new, resources, cmd, end, ask, no_ask):
    info = {}
    # A command that asks before acting on another session's things (other_session), or one this machine doesn't
    # know (it might): ask the peer what the call names there, so the session it belongs to (pc:a) is one of the
    # resources the grants and the defaults' asks see here, whatever type named it (a plugin's, not routed).
    may_ask = cmd is None or bool(getattr(cmd, "other_session", None))
    resources, names = resolve(store, p, name, new, caller, resources, end, info, need=may_ask)
    if cmd is None and info.get("other_session") and not caller.is_user:
        raise CmdError("denied", f"{name}: this machine has no such command, so it can't ask you before it acts on "
                                 f"another session's things on {p.name}: only you can, from the phone (or install "
                                 "the same plugin here)")
    c = registry.Call(store, name, args or {}, caller)
    c.resources, c.grant_names = list(resources), names
    handles = cmd is not None and cmd.handles
    if not caller.is_user and reg.decide(store, caller, name, resources, c)[0] == "ask":
        # The hub would ask you, but the peer never asks for a call from another machine: if it would refuse it
        # (its own deny, or an ask of its own, e.g. the defaults' on another session), say so now, not after your OK.
        if "decision" not in info:
            resolve(store, p, name, new, caller, resources, end, info, need=True)
        d, why = info.get("decision") or ("allow", "")
        if d != "allow":
            raise CmdError("denied", f"{name}: {p.name} would refuse it, so you aren't asked here ({p.name}: {why}"
                                     + ("; it never asks for a call from another machine: it needs a grant there, in "
                                        "grants.json's \"peers\" section, that allows it" if d == "ask" else "")
                                     + ")")
    c.bound = None   # (set by an ask)
    _clear_within(reg, store, caller, name, resources, c, end, p, ask=ask and not handles,
               no_ask=("but it makes a handle that is checked again on every use: it needs a grant that allows it"
                       if handles else no_ask or "and a watch can't ask: it needs a grant that allows it"))
    if c.bound is not None and "versions" in info:   # you said OK: about what it named there then, the same ones now
        again = {}
        resolve(store, p, name, new, caller, resources, end, again, need=True)   # as the first, when nothing named there
        if again.get("versions") != info["versions"] or _unknown(info["versions"][1]):
            raise CmdError("conflict", f"{name}: what you were asked about changed on {p.name} meanwhile (another "
                                       "session of that name, or a new version): call it again")
    code, obj = _send(p, f"/api/peer/cmd/{quote(name)}", new or {}, caller, _left(end, p, new))
    if code != 200 or "result" not in obj:
        raise _error(p, code, obj)
    origin = objects.origin(caller, name, resources)
    try:
        return True, rewrite_result(store, p.name, name, obj["result"], origin)
    except Exception as e:   # a shape nothing foresaw: that call's failure, never the transport's
        raise CmdError("failed", f"{p.name} answered something unexpected ({type(e).__name__})") from None


def rewrite_result(store, peer, name, value, origin, seen=None):
    """A peer's result as the hub gives it: MACHINE: put back on what names a session or page there, and each
    handle replaced by a hub handle standing for it (`seen`: remote id -> hub id, kept across a watch's messages).
    Nothing else is touched: a result is data, and the caller treats it as untrusted like any other."""
    seen = {} if seen is None else seen
    ps = store.peers

    def collect(v):
        if isinstance(v, dict):
            if len(v) == 1:
                (k, x), = v.items()
                if k in objects.KINDS and peers.is_id(x) and x not in seen:
                    seen[x] = ps.handles.new(peer, k, x, origin)
            for x in v.values():
                collect(x)
        elif isinstance(v, list):
            for x in v:
                collect(x)
    collect(value)
    j = lambda x: peers.join(peer, x)  # noqa: E731

    def walk(v):
        if isinstance(v, str):
            return seen.get(v, v)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if not isinstance(v, dict):
            return v
        out = {}
        for k, x in v.items():
            if k in ("session", "was") and isinstance(x, str) and core.valid_name(x):
                out[k] = j(x)
            elif k == "session" and isinstance(x, dict) and core.valid_name(x.get("name")):
                out[k] = dict(walk(x), name=j(x["name"]), machine=peer)
            elif k == "page" and peers.is_id(x) and x not in seen:
                out[k] = j(x)
            elif k == "pages" and isinstance(x, dict):
                out[k] = {(j(kk) if peers.is_id(kk) else kk): walk(vv) for kk, vv in x.items()}
            else:
                out[k] = walk(x)
        if isinstance(v.get("session"), str) and peers.is_id(v.get("id")) and v["id"] not in seen:
            out["id"] = j(v["id"])   # a page
        return out
    out = walk(value)
    if name == "prompt.cancel" and isinstance(out, dict) and peers.is_id(out.get("prompt")):
        out["prompt"] = j(out["prompt"])   # (only there: an event's data.prompt is what was typed)
    if name == "session.list" and isinstance(out, list):
        out = [dict(s, name=j(s["name"]), machine=peer) if isinstance(s, dict) and core.valid_name(s.get("name"))
               else s for s in out]
    return out


# ------------------------------------------------------------------ registries, completion
def describe(store, machine, name=None):
    """GET /api/cmd (or /api/cmd/NAME) of a machine: its own registry, never merged with this one's."""
    p = store.peers.get(machine) if store.peers else None
    if p is None:
        raise CmdError("not_found", f"no machine named {machine!r} (see `grovy peer ls`)")
    try:
        code, obj = p.call("GET", "/api/cmd" + (f"/{quote(name)}" if name else ""))
    except peers.PeerError as e:
        raise CmdError("unavailable", str(e)) from None
    if code != 200:
        raise _error(p, code, obj)
    if not name and obj.get("forwarding") != 1:   # a grovyd with /api/cmd but not /api/peer/...: commands can't go there
        raise CmdError("not_found", f"{p.name}: {OLDER}", {"machine": p.name, "older": True})
    return dict(obj, machine=machine)


# Completion lists names, so a caller other than the user gets a type's candidates only where it may run the command
# that lists them (on the hub and, as the caller the hub attests, on the peer); other types complete for the user only.
COMPLETE_AS = {"grovy:session": "session.list", "grovy:page": "page.list"}


def listing_for(store, type_name):
    """The command that lists a domain type's values (COMPLETE_AS, or what a plugin's type declares: listed_by), or
    None."""
    t = store.registry.types.get(type_name) if isinstance(type_name, str) else None
    return COMPLETE_AS.get(type_name) or getattr(t, "listed_by", None)


def may_complete(store, caller, type_name, resources=()):
    """Whether `caller` may have `type_name`'s candidates here: the user, or one its listing command is allowed to."""
    if caller is None or caller.is_user:
        return True
    cmd = listing_for(store, type_name)
    return cmd is not None and store.registry.decide(store, caller, cmd, list(resources))[0] == "allow"


def complete(store, type_name, prefix, machine=None, caller=None):
    """Candidates on another machine (machine given, or a MACHINE: prefix), MACHINE: put back on them; None when
    this machine's own completion applies. A caller other than the user: only where its grants here allow the
    listing command (COMPLETE_AS), asked of the peer as that caller (/api/peer/complete: its grants there too)."""
    ps = _peers(store)
    if not ps:
        return None
    got = peers.split(prefix) if machine is None else None
    if machine is None and got is None:
        return None
    m, rest = (got if got else (machine, prefix))
    p = ps.get(m)
    if p is None:
        return []
    user = caller is None or caller.is_user
    if not user and (forwarded(caller) or not may_complete(store, caller, type_name, [("grovy:machine", m)])):
        return []
    q = urlencode({"type": type_name, "prefix": rest})
    try:
        if user:
            code, obj = p.call("GET", "/api/cmd-complete?" + q, timeout=3)
        else:   # (an older peer has no such route: 404, nothing)
            code, obj = p.call("GET", "/api/peer/complete?" + q, headers={HEADER: header_for(caller)}, timeout=3)
    except peers.PeerError:
        return []
    res = obj.get("result") if code == 200 else None
    if not isinstance(res, list):
        return []
    routed = type_name in ROUTED
    return [peers.join(m, x) if routed else x for x in res[:200]
            if isinstance(x, str) and (not routed or (x != "self" and not x.startswith("self/")))]


def listed_names(store, prefix, caller=None):
    """Other machines' session names (pc:NAME) from the lists the hub already holds (no request): for completion, the
    user's only (they are the user's view of those machines; anyone else gets a machine's names by asking it, pc:)."""
    ps = _peers(store)
    if not ps or not (caller is None or caller.is_user):
        return []
    out = []
    for p in list(ps.peers.values()):
        out += [s["name"] for s in p.listed() if isinstance(s.get("name"), str) and s["name"].startswith(prefix)]
    return sorted(out)


# ------------------------------------------------------------------ watches across machines
def watch(store, caller, cmd=None, args=None, handle=None, min_interval=0.0, client=None, machine=None):
    """A watch on another machine (its arguments, a hub handle of a peer's, or `machine`): a RemoteSub, or None
    when it is this machine's. Raises CmdError (nothing is watched)."""
    reg = store.registry
    if handle is not None:
        px = proxy(store, handle)
        if px is None:
            if machine is not None:
                raise CmdError("invalid", "a handle says its machine: no machine beside it")
            return None
        _not_again(caller)
        check_origin(store, px)
        p = store.peers.get(px.peer)
        if p is None:
            raise CmdError("not_found", f"no machine named {px.peer!r} (see `grovy peer ls`)")
        q = {"handle": px.rid}
        org = px.origin

        def check():
            check_origin(store, px)
    else:
        r = route(store, cmd, args, machine)
        if r is None:
            return None
        p, new, resources, used = r
        _not_again(caller)
        c = reg.get(cmd)
        if c is not None and not c.read:
            raise CmdError("invalid", f"{cmd} isn't a read command: only those can be watched")
        if isinstance(new, dict) and new.get("wait"):
            raise CmdError("invalid", "wait: not in a watch (the watch itself waits for changes)")
        if not caller.is_user and ((c is not None and c.user_only) or cmd in grants.NEVER):
            raise CmdError("denied", f"{cmd} is yours alone: it can only be run from the phone")
        for px in used:
            check_origin(store, px)
        typed_deny(reg, store, caller, cmd, args, resources)
        resources, names = resolve(store, p, cmd, new, caller, resources)
        call = registry.Call(store, cmd, args or {}, caller)
        call.grant_names = names
        reg._clear(store, caller, cmd, resources, call, call.args, ask=False,
                   no_ask="and a watch can't ask: it needs a grant that allows it")
        q = {"cmd": cmd, "args": json.dumps(new or {})}
        org = objects.origin(caller, cmd, resources)

        def check():
            if not caller.is_user and ((c is not None and c.user_only) or cmd in grants.NEVER):
                raise CmdError("denied", f"{cmd} is yours alone")
            if reg.authorize(store, caller, cmd, resources, call) != "allow":
                raise CmdError("denied", f"{cmd}: no longer allowed for {caller.describe()}")
    if isinstance(min_interval, bool) or not isinstance(min_interval, (int, float)) or not 0 <= min_interval <= 3600:
        raise CmdError("invalid", "min: seconds between messages, 0 to 3600")
    if min_interval:
        q["min"] = min_interval
    sub = RemoteSub(store, p, caller, "/api/peer/watch?" + urlencode(q), check, client, cmd, org)
    with store.objects.cond:
        store.objects._room(caller, client)
    sub.open_first()   # raises: the peer refused it, or doesn't answer
    try:
        store.objects.count_part(caller, sub)
    except CmdError:
        sub.close()
        raise
    return sub


def _shut(c, r=None, close=True):
    """End a stream's connection: its socket shut down (a blocked read returns), then closed."""
    sock = getattr(c, "raw", None) or c.sock
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    if close:
        if r is not None:
            r.close()
        c.close()
        if sock is not None:
            sock.close()


class RemoteSub:
    """A watch followed on a peer: the hub holds one stream from the peer (/api/peer/watch, as the caller's attested
    principal) and passes its "changed" messages on with MACHINE: put back and handles proxied. Like
    objects.Subscription: next(timeout), close(); counted against the caller's caps here. Each message re-checks the
    caller on the hub first. When the link drops it says so once ({"error": unavailable}) and follows again when it
    is back (the first message then is the value as it is)."""

    def __init__(self, store, p, caller, path, check, client, cmd, origin):
        self.store, self.peer, self.caller, self.path, self.check = store, p, caller, path, check
        self.client, self.opened, self.cmd, self.origin = client, time.monotonic(), cmd, origin
        self.cond = threading.Condition()
        self.msg, self.ended, self.closed, self.final = None, False, False, False
        self.counted, self.cause, self.conn, self.seen = None, None, None, {}

    # -- the peer's side
    def _open(self):
        """(connection, response) of a stream the peer accepted. Raises CmdError (refused, unreachable)."""
        p = self.peer
        c = p.connection(peers.STREAM_TIMEOUT)
        try:
            c.connect()
            c.raw = c.sock   # (http.client lets go of it once a closing response arrives: close() needs it)
            c.request("GET", self.path, headers=p.headers({HEADER: header_for(self.caller)}))
            r = c.getresponse()
        except (OSError, http.client.HTTPException) as e:
            _shut(c)
            raise CmdError("unavailable", p.unreachable(e)) from None
        p.seen()
        if r.status == 200:
            return c, r
        try:
            raw = r.read(1 << 20)
        except (OSError, http.client.HTTPException):
            raw = b""
        finally:
            c.close()
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            obj = None
        raise _error(p, r.status, obj if isinstance(obj, dict) else {})

    def open_first(self):
        c, r = self._open()
        self.conn = c
        threading.Thread(target=self._run, args=(c, r), name=f"grovy-rwatch-{self.peer.name}", daemon=True).start()

    def _put(self, m=None, end=False):
        with self.cond:
            if m is not None:
                self.msg = m
            self.ended = self.ended or end
            self.cond.notify_all()

    def _read(self, c, r):
        """Pass the stream's messages on until it ends: True when the peer ended the watch, False when the link
        dropped."""
        try:
            while not self.closed:
                line = r.fp.readline(WATCH_LINE_MAX + 1)
                if not line:
                    return False
                if not line.startswith(b"data:"):
                    continue
                try:
                    m = json.loads(line[5:])
                except (ValueError, RecursionError):
                    continue
                if not isinstance(m, dict):
                    continue
                if m.get("end"):
                    return True
                self._put(self._rewrite(m))
        except (OSError, http.client.HTTPException, ValueError):
            return False
        finally:
            _shut(c, r)
        return True

    def _rewrite(self, m):
        out = {"version": m.get("version") if isinstance(m.get("version"), str) else None}
        if "error" in m:
            e = m["error"] if isinstance(m["error"], dict) else {}
            code = e.get("code") if e.get("code") in registry.ERRORS else "failed"
            out["error"] = {"code": code, "message": f"{self.peer.name}: {_clean(e.get('message') or '')}"}
            return out
        key = "result" if "result" in m else "value"
        try:
            out[key] = rewrite_result(self.store, self.peer.name, self.cmd or "", m.get(key), self.origin, self.seen)
        except Exception as e:   # never the hub's own error
            out["error"] = {"code": "failed", "message": f"{self.peer.name} sent something unexpected ({type(e).__name__})"}
        return out

    def _run(self, c, r):
        delay = 1
        while not self.closed:
            started = time.monotonic()
            if self._read(c, r) or self.closed:
                self._put(end=True)
                return
            self.conn = None
            self._put({"version": None, "error": {"code": "unavailable", "message":
                       f"{self.peer.name}: the link dropped; following again once it is back"}})
            while not self.closed:
                if time.monotonic() - started > 60:
                    delay = 1
                time.sleep(delay)
                delay = min(delay * 2, peers.BACKOFF_MAX)
                if self.closed or self.store.peers.get(self.peer.name) is not self.peer:
                    self._put({"version": None, "error": {"code": "not_found", "message":
                               f"{self.peer.name} is no longer one of this grovy's machines"}}, end=True)
                    return
                try:
                    c, r = self._open()
                except CmdError as e:
                    if e.code == "unavailable":
                        continue
                    self._put({"version": None, "error": e.to_json()["error"]}, end=True)
                    return
                self.conn = c
                if self.closed:   # closed while reconnecting: close() couldn't reach this connection
                    _shut(c, r)
                    return
                break

    # -- the caller's side
    def next(self, timeout=None):
        end = None if timeout is None else time.monotonic() + timeout
        with self.cond:
            while True:
                if self.closed or self.final:
                    return {"end": True}
                if self.msg is not None:
                    m, self.msg = self.msg, None
                    break
                if self.ended:
                    self.final = True
                    return {"end": True}
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    return None
                self.cond.wait(left)
        try:
            self.check()   # re-checked on the hub before every message (outside the lock)
        except CmdError as e:
            self.final = True
            self.close()
            return {"version": m.get("version"), "error": e.to_json()["error"]}
        return m

    def __iter__(self):
        while True:
            m = self.next()
            if m.get("end"):
                return
            yield m

    def close(self):
        with self.cond:
            was, self.closed = self.closed, True
            self.cond.notify_all()
        if not was:
            self.store.objects.uncount_part(self)
        c = self.conn
        if c is not None:
            _shut(c, close=False)   # (the reader thread closes it: this only ends its read at once)
