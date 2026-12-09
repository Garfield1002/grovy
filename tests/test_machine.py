"""machine.* (grovylib/machinecmds.py): the machines grovy reaches and what each says about itself, through the public
command interface (registry.call, the socket, HTTP /api/cmd, watches, rules), here and on a peer."""
from _base import *  # noqa: F401,F403
from grovylib import corecmds, grants, hostinfo, machinecmds, peercmds, registry, rules, schema, watches

import test_peers as tp

U = registry.Caller.user()
S = lambda name: registry.Caller("session", name)   # noqa: E731
GIB, MIB = 1 << 30, 1 << 20
LIST_SCHEMA = {"type": "array", "items": machinecmds.LIST_ITEM}
# A rule's map over machine.get: low / fine, unreachable when the machine doesn't answer, unknown when it can't tell.
DISK_MAP = ('match _.disks.any(d => d.free < 1000000000) { ok(v) => v ? "low" : "fine", err(e) => "unreachable", '
            'unknown => "unknown", none => "unknown" }')
DISK_FN = ('s => s == "low" ? [{cmd: "notification.new", args: {text: "disk low", kind: "error"}}] : '
           's == "unreachable" ? [{cmd: "notification.new", args: {text: "machine unreachable", kind: "error"}}] : []')


class FakeHost:
    """What hostinfo reads, made up: every read moves the CPU counters by 100 jiffies, `share` of them busy."""

    def __init__(self):
        self.busy = self.total = 0
        self.share, self.load, self.up = 0.10, (0.5, 0.4, 0.3), 1000.0
        self.mem = (8 * GIB, 4 * GIB)
        self.disks = [("/", 100 * GIB, 50 * GIB), ("/data", 500 * GIB, 400 * GIB)]
        self.no_proc = False
        self.reads = 0

    def cpu_times(self):
        if self.no_proc:
            return None
        self.total += 100
        self.busy += round(100 * self.share)
        return self.busy, self.total

    def read(self):
        self.reads += 1
        self.up += 1   # uptime moves on every read: never a change for a watch
        if self.no_proc:
            return {"cpu": None, "cores": 4, "load": self.load, "memory": None, "disks": None, "uptime": None,
                    "unknown": {k: hostinfo.NOT_HERE for k in ("cpu", "memory", "disks", "uptime")}}
        return {"cpu": self.cpu_times(), "cores": 4, "load": self.load, "memory": self.mem, "disks": list(self.disks),
                "uptime": self.up, "unknown": {}}


def fast_sampler(case):
    for k, v in (("SAMPLE_EVERY", 0.05), ("IDLE_STOP", 0.5), ("FRESH", 0.0), ("CPU_WINDOW", (0.0, 10.0))):
        m = mock.patch.object(machinecmds, k, v)
        m.start()
        case.addCleanup(m.stop)


def fake_host(case, st):
    h = FakeHost()
    machinecmds.machine_of(st).host = h
    return h


def write_grants(obj):
    p = grants.path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w") as f:
        json.dump(obj, f)
    os.replace(p + ".tmp", p)


def drop_grants():
    try:
        os.unlink(grants.path())
    except FileNotFoundError:
        pass


def until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.02)
    return cond()


class Case(StoreCase):
    def setUp(self):
        super().setUp()
        drop_grants()
        self.addCleanup(drop_grants)
        fast_sampler(self)
        notes = mock.patch.dict(corecmds._notes, clear=True)   # (notification.new's per-minute caps)
        notes.start()
        self.addCleanup(notes.stop)

    def call(self, name, args=None, caller=U, **kw):
        return self.store.registry.call(self.store, name, args or {}, caller, **kw)

    def refuse(self, name, args=None, caller=U, code="invalid"):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        self.assertEqual(c.exception.code, code, c.exception.message)
        return c.exception


class TestMachineGet(Case):
    @unittest.skipUnless(os.path.exists("/proc/stat"), "a Linux host")
    def test_this_host_matches_the_schema(self):
        got = self.call("machine.get")
        schema.validate(machinecmds.GET_RETURNS, got, "")
        self.assertIsInstance(got["cpu"], int)
        self.assertTrue(0 <= got["cpu"] <= 100)
        self.assertEqual(len(got["load"]), 3)
        self.assertIsInstance(got["memory"]["total"], int)
        self.assertIsInstance(got["disks"], list)
        for d in got["disks"]:
            self.assertFalse(d["mount"].startswith(("/proc", "/sys")), d)
            self.assertEqual(d["free"] % MIB, 0)   # whole MiB
        described = self.call("command.get", {"name": "machine.get"})
        self.assertEqual(described["returns"], machinecmds.GET_RETURNS)
        self.assertTrue(described["read"] and described["caller_independent"])

    def test_values_move_in_steps(self):
        h = fake_host(self, self.store)
        first = self.call("machine.get")
        self.assertEqual(first["cpu"], 10)
        self.assertEqual(first["memory"], {"total": 8 * GIB, "available": 4 * GIB})
        self.assertEqual(first["load"], [0.5, 0.4, 0.3])
        h.share, h.load = 0.13, (0.53, 0.4, 0.3)
        h.mem = (8 * GIB, 4 * GIB + 10 * MIB + 12345)
        h.disks[0] = ("/", 100 * GIB, 50 * GIB - 100 * MIB)
        again = self.call("machine.get")
        self.assertEqual({k: v for k, v in again.items() if k != "uptime"},
                         {k: v for k, v in first.items() if k != "uptime"})   # all within their steps
        self.assertNotEqual(again["uptime"], first["uptime"])
        h.share, h.load = 0.30, (0.7, 0.4, 0.3)
        h.mem = (8 * GIB, 3 * GIB + 12345)
        h.disks[0] = ("/", 100 * GIB, 40 * GIB + 12345)
        moved = self.call("machine.get")
        self.assertEqual(moved["cpu"], 30)
        self.assertEqual(moved["load"], [0.7, 0.4, 0.3])
        self.assertEqual(moved["memory"]["available"], 3 * GIB)   # rounded down to whole MiB
        self.assertEqual(moved["disks"][0], {"mount": "/", "total": 100 * GIB, "free": 40 * GIB})
        schema.validate(machinecmds.GET_RETURNS, moved, "")

    def test_what_this_system_cant_tell_is_unknown(self):
        h = fake_host(self, self.store)
        h.no_proc = True
        got = self.call("machine.get")
        schema.validate(machinecmds.GET_RETURNS, got, "")
        for v in (got["cpu"], got["memory"]["total"], got["memory"]["available"], got["disks"], got["uptime"]):
            self.assertEqual(v, {"$unknown": {"reason": hostinfo.NOT_HERE}})
        self.assertEqual(got["load"], [0.5, 0.4, 0.3])   # what it can tell, it tells
        self.assertEqual(got["cores"], 4)
        sub = watches.subscribe(self.store, U, "machine.get", {}, map="_.disks.any(d => d.free < 10) ?? false")
        self.addCleanup(sub.close)
        self.assertIs(sub.next(2)["result"], False)   # ?? is where the caller picks a default
        sub2 = watches.subscribe(self.store, U, "machine.get", {}, map="_.disks.any(d => d.free < 10) is unknown")
        self.addCleanup(sub2.close)
        self.assertIs(sub2.next(2)["result"], True)

    def test_a_disk_whose_size_cant_be_read(self):
        h = fake_host(self, self.store)
        h.disks = [("/", 100 * GIB, 50 * GIB), ("/stuck", None, None)]
        got = self.call("machine.get")
        schema.validate(machinecmds.GET_RETURNS, got, "")
        self.assertIn("$unknown", got["disks"][1]["free"])

    def test_disks_are_real_filesystems_once_each(self):
        mounts = ("udev /dev devtmpfs rw 0 0\ntmpfs /run tmpfs rw 0 0\nproc /proc proc rw 0 0\n"
                  "overlay /var/lib/docker/x overlay rw 0 0\n/dev/sda1 / ext4 rw 0 0\n"
                  "/dev/sda1 /srv/bind ext4 rw 0 0\n/dev/loop3 /snap/core/1 squashfs ro 0 0\n"
                  "/dev/sdb1 /mnt/my\\040disk ext4 rw 0 0\ntank/home /home zfs rw 0 0\n"
                  "server:/x /net nfs4 rw 0 0\n")
        path = os.path.join(self.dir, "mounts")
        with open(path, "w") as f:
            f.write(mounts)
        stat = types.SimpleNamespace(f_blocks=1000, f_frsize=4096, f_bavail=500)
        with mock.patch.object(hostinfo, "MOUNTS", path), mock.patch.object(hostinfo.os, "statvfs", lambda p: stat):
            got = hostinfo.disks()
        self.assertEqual([d[0] for d in got], ["/", "/home", "/mnt/my disk"])
        self.assertEqual(got[0][1:], (4096000, 2048000))
        with mock.patch.object(hostinfo, "MOUNTS", os.path.join(self.dir, "none")):
            self.assertIsNone(hostinfo.disks())

    def test_a_watch_says_changed_only_on_a_real_change(self):
        h = fake_host(self, self.store)
        sub = self.store.objects.subscribe(U, "machine.get", {})
        first = sub.next(2)["result"]
        self.assertTrue(until(lambda: self.store.objects.watched("machine")))
        reads = h.reads
        self.assertTrue(until(lambda: h.reads > reads + 3))   # the sampler measures while it is watched
        h.mem = (8 * GIB, 4 * GIB + 20 * MIB)   # within its step; uptime moves on every read
        self.assertIsNone(sub.next(0.6))
        h.mem = (8 * GIB, 2 * GIB)
        m = sub.next(3)
        self.assertEqual(m["result"]["memory"]["available"], 2 * GIB)
        self.assertNotEqual(m["result"]["memory"], first["memory"])
        sub.close()
        self.assertFalse(self.store.objects.watched("machine"))
        st = machinecmds.machine_of(self.store)
        self.assertTrue(until(lambda: st.thread is None, 3))   # nobody watches: the sampler stops
        reads = h.reads
        time.sleep(0.3)
        self.assertEqual(h.reads, reads)

    def test_from_a_session_and_denied_by_a_grant(self):
        fake_host(self, self.store)
        self.assertIn("cpu", self.call("machine.get", caller=S("a")))   # read-only: allowed by the defaults
        self.assertEqual(self.call("machine.list", caller=S("a"))[0]["here"], True)
        write_grants({"sessions": {"a": {"deny": ["machine.*"]}}})
        self.refuse("machine.get", caller=S("a"), code="denied")
        self.refuse("machine.list", caller=S("a"), code="denied")
        self.assertIn("cpu", self.call("machine.get", caller=S("b")))
        self.refuse("machine.get", {"machine": "pc"}, code="invalid")   # beside the arguments, never in them
        with self.assertRaises(registry.CmdError) as c:
            self.store.registry.call(self.store, "machine.get", {}, U, machine="pc")
        self.assertEqual(c.exception.code, "not_found")   # no peers.json: no such machine


class TestMachineList(Case):
    def test_without_peers(self):
        got = self.call("machine.list")
        schema.validate(LIST_SCHEMA, got, "")
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["name"], got[0]["here"], got[0]["state"]), (peercmds.hub_name(), True, "online"))

    def test_peers_states_and_a_watch_on_them(self):
        conf = os.path.join(self.dir, "peers.json")
        tp.peers.write_config({"pc": {"socket": os.path.join(self.dir, "pc.sock"), "token": tp.PEER_TOKEN,
                                      "tls": False}}, conf)
        self.store.peers = tp.peers.Peers(self.store, path=conf, start=False)
        self.store.peers.reload()
        got = self.call("machine.list")
        schema.validate(LIST_SCHEMA, got, "")
        self.assertEqual([(m["name"], m["here"], m["state"], m["last_seen"]) for m in got][1:],
                         [("pc", False, "connecting", None)])
        self.assertIn("$unknown", got[1]["version"])
        sub = self.store.objects.subscribe(U, "machine.list", {})
        self.addCleanup(sub.close)
        sub.next(2)
        p = self.store.peers.get("pc")
        p.last_seen = 1_000_000_059.5
        p._offline("the link closed")
        m = sub.next(3)
        self.assertEqual((m["result"][1]["state"], m["result"][1]["error"], m["result"][1]["last_seen"]),
                         ("offline", "the link closed", 1_000_000_020))   # to the minute
        self.store.publish(None)   # something else changed: machine.list didn't
        self.assertIsNone(sub.next(0.5))


class TestNotificationNew(Case):
    def test_who_says_it(self):
        self.assertEqual(self.call("notification.new", {"text": "hi"})["session"], None)
        self.assertEqual(self.call("notification.new", {"text": "x", "kind": "error"}, caller=S("a"))["session"], "a")
        got = self.call("notification.new", {"text": "y"}, caller=registry.Caller("local"))
        self.assertEqual(got["text"], "a program on this computer: y")   # never passed off as grovy's own
        recs = self.call("notification.list", {"from": 1})["records"]
        self.assertEqual([(r["session"], r["kind"], r["text"]) for r in recs],
                         [(None, "done", "hi"), ("a", "error", "x"), (None, "done", "a program on this computer: y")])
        self.refuse("notification.new", {"text": "z", "kind": "input"})   # "needs you" is grovy's to say

    def test_a_minute_cap_for_others(self):
        for i in range(10):
            self.call("notification.new", {"text": str(i)}, caller=S("a"))
        self.refuse("notification.new", {"text": "11"}, caller=S("a"), code="unavailable")
        self.call("notification.new", {"text": "b"}, caller=S("b"))   # each caller its own
        for i in range(12):
            self.call("notification.new", {"text": str(i)})   # yours aren't capped


class TestMachineRule(Case):
    """A rule watching machine.get, through the public commands: low disk -> a notification."""

    def setUp(self):
        super().setUp()
        self.reg.stop()
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a", "created": 1},
                                                                    "b": {"cwd": "/b", "created": 2}})
        self.reg.start()
        self.rules = rules.Rules(self.store)
        self.store.rules = self.rules
        self.rules.start()
        self.addCleanup(self.rules.stop)

    def texts(self):
        return [r["text"] for r in self.call("notification.list", {"from": 1})["records"]]

    def test_low_disk_notifies_once(self):
        h = fake_host(self, self.store)
        r = self.call("rule.new", {"watch": {"cmd": "machine.get", "map": DISK_MAP}, "fn": DISK_FN, "name": "disk"})
        self.assertTrue(until(lambda: self.call("rule.get", {"rule": r["id"]})["evaluations"] >= 1))
        self.assertNotIn("disk low", self.texts())
        h.disks[1] = ("/data", 500 * GIB, 900 * MIB)
        self.assertTrue(until(lambda: "disk low" in self.texts()))
        h.disks[1] = ("/data", 500 * GIB, 800 * MIB)   # still low: no edge, no second notification
        time.sleep(0.5)
        self.assertEqual(self.texts().count("disk low"), 1)
        h.no_proc = True   # can't tell any more: the rule says nothing (it isn't "fine", nor "low")
        self.assertTrue(until(lambda: self.call("rule.get", {"rule": r["id"]})["evaluations"] >= 3))
        self.assertEqual(self.texts().count("disk low"), 1)

    def test_a_sessions_rule(self):
        h = fake_host(self, self.store)
        h.disks[1] = ("/data", 500 * GIB, 900 * MIB)
        self.call("rule.new", {"watch": {"cmd": "machine.get", "map": DISK_MAP}, "fn": DISK_FN}, caller=S("a"))
        self.assertTrue(until(lambda: any(r["session"] == "a" and r["text"] == "disk low"
                                          for r in self.call("notification.list", {"from": 1})["records"])))


class TestMachineHttp(unittest.TestCase):
    """HTTP /api/cmd and the socket (the CLI in a subprocess), as the phone and a terminal call it."""

    def setUp(self):
        self.sdir = tempfile.mkdtemp(dir=TMP)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}})
        self.reg.start()
        self.store = store.Store(self.sdir, tmux_live=lambda: {"a": "%1"}, paste=lambda *a: None)
        self.store.reconcile()
        fake_host(self, self.store).disks = [("/", 100 * GIB, 50 * GIB)]
        self.httpd = tp.serve(self.store, "tok")
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        with mock.patch.dict(os.environ, {"GROVY_STATE_DIR": self.sdir}):
            self.sock = grovyd.SockServer(core.sock_path(), grovyd.SockHandler)
        self.sock.store, self.sock.url = self.store, "http://grovy.test/"
        threading.Thread(target=self.sock.serve_forever, daemon=True).start()

    def tearDown(self):
        self.sock.shutdown()
        self.sock.server_close()
        self.httpd.stopping = True
        self.httpd.shutdown()
        self.httpd.server_close()
        self.reg.stop()

    def test_http(self):
        r = urllib.request.Request(self.base + "/api/cmd/machine.get", data=b"{}",
                                   headers={"Authorization": "Bearer tok", "Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=5) as resp:
            got = json.loads(resp.read())["result"]
        schema.validate(machinecmds.GET_RETURNS, got, "")
        self.assertEqual(got["disks"], [{"mount": "/", "total": 100 * GIB, "free": 50 * GIB}])

    def test_cli(self):
        env = dict(os.environ, GROVY_STATE_DIR=self.sdir, PYTHONPATH=ROOT)
        env.pop("GROVY_SESSION", None)
        r = subprocess.run([sys.executable, os.path.join(ROOT, "grovy.py"), "machine", "get", "--json"], env=env,
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["disks"][0]["mount"], "/")
        r = subprocess.run([sys.executable, os.path.join(ROOT, "grovy.py"), "machine", "list"], env=env,
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("online", r.stdout)


class TestMachinePeers(tp.PeerLink):
    """machine.* across machines: `machine` beside the arguments, the peer's own numbers, a rule on the hub over
    the peer's disks, and the peer going offline."""

    def setUp(self):
        super().setUp()
        drop_grants()
        self.addCleanup(drop_grants)
        fast_sampler(self)
        self.hub_host, self.pc_host = fake_host(self, self.hub), fake_host(self, self.peer)
        self.pc_host.disks = [("/pc", 10 * GIB, 5 * GIB)]

    def call(self, name, args=None, caller=U, machine=None):
        return self.hub.registry.call(self.hub, name, args or {}, caller, machine=machine)

    def test_get_and_list_across(self):
        got = self.call("machine.get", machine="pc")
        schema.validate(machinecmds.GET_RETURNS, got, "")
        self.assertEqual(got["disks"], [{"mount": "/pc", "total": 10 * GIB, "free": 5 * GIB}])   # pc's own
        self.assertNotEqual(self.call("machine.get")["disks"], got["disks"])
        code, r = self.post("/api/cmd/machine.get?machine=pc", {})
        self.assertEqual((code, r["result"]["disks"][0]["mount"]), (200, "/pc"))
        self.assertIn("cpu", self.call("machine.get", caller=S("a"), machine="pc"))   # a session, via the defaults
        ms = self.call("machine.list")
        schema.validate(LIST_SCHEMA, ms, "")
        self.assertEqual([(m["name"], m["state"]) for m in ms][1:], [("pc", "online")])
        self.assertIsInstance(ms[1]["last_seen"], int)
        self.fwd.stop()
        self.assertTrue(wait_until_offline(self))
        ms = self.call("machine.list")
        self.assertEqual(ms[1]["state"], "offline")
        self.assertTrue(ms[1]["error"])
        with self.assertRaises(registry.CmdError) as c:
            self.call("machine.get", machine="pc")
        self.assertEqual(c.exception.code, "unavailable")   # nothing ran there: the caller can ?? it

    def test_a_rule_on_the_hub_over_the_peers_disks(self):
        rs = rules.Rules(self.hub)
        self.hub.rules = rs
        rs.start()
        self.addCleanup(rs.stop)
        r = self.call("rule.new", {"watch": {"cmd": "machine.get", "machine": "pc", "map": DISK_MAP},
                                   "fn": DISK_FN.replace("disk low", "pc disk low"), "name": "pc-disk"})
        texts = lambda: [x["text"] for x in self.call("notification.list", {"from": 1})["records"]]  # noqa: E731
        self.assertTrue(until(lambda: self.call("rule.get", {"rule": r["id"]})["evaluations"] >= 1, 10))
        self.assertTrue(until(lambda: self.peer.objects.watched("machine"), 5))   # pc samples: the hub watches it
        self.hub_host.disks = [("/", 100 * GIB, 1 * MIB)]   # the hub's own disk: not what the rule watches
        time.sleep(0.5)
        self.assertNotIn("pc disk low", texts())
        self.pc_host.disks = [("/pc", 10 * GIB, 300 * MIB)]
        self.assertTrue(until(lambda: "pc disk low" in texts(), 10), texts())
        self.fwd.stop()   # pc goes offline: the rule hears an Err, not "fine"
        self.assertTrue(until(lambda: "machine unreachable" in texts(), 15), texts())
        self.assertEqual(texts().count("pc disk low"), 1)


def wait_until_offline(case):
    return tp.wait_for(lambda: case.pc().status()["state"] == "offline", timeout=10)


if __name__ == "__main__":
    unittest.main()
