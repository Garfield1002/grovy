"""machine.* (grovylib/machinecmds.py): the machines grovy reaches and what each says about itself, through the public
command interface (registry.call, the socket, HTTP /api/cmd, watches, rules), here and on a peer."""
from _base import *  # noqa: F401,F403
from grovylib import corecmds, grants, hostinfo, machinecmds, peercmds, registry, rules, schema, watches
import collections  # noqa: E402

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
        self.cores = 4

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
        return {"cpu": self.cpu_times(), "cores": self.cores, "load": self.load, "memory": self.mem, "disks": list(self.disks),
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
        for _ in range(20):   # the first reading may be "measuring" (documented); on a loaded host, ask again
            if isinstance(got["cpu"], int):
                break
            self.assertIn("measuring", got["cpu"]["$unknown"]["reason"])
            time.sleep(0.5)
            got = self.call("machine.get")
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
        self.assertEqual(got[0][1:], (4096000, 2048000, None))
        with mock.patch.object(hostinfo, "MOUNTS", os.path.join(self.dir, "none")):
            self.assertIsNone(hostinfo.disks())

    def test_mount_points_are_bytes(self):
        """A mount point in UTF-8 (or not UTF-8 at all) was read as ASCII with replacements: shown garbled, and its
        size asked of a path that doesn't exist (unknown)."""
        path = os.path.join(self.dir, "mounts")
        with open(path, "wb") as f:
            f.write(b"/dev/sdc1 /media/Cl\xc3\xa9\\040USB vfat rw 0 0\n/dev/sdd1 /media/\xff ext4 rw 0 0\n")
        asked = []

        def statvfs(p):
            asked.append(p)
            return types.SimpleNamespace(f_blocks=10, f_frsize=4096, f_bavail=5)
        with mock.patch.object(hostinfo, "MOUNTS", path), mock.patch.object(hostinfo.os, "statvfs", statvfs):
            got = hostinfo.disks()
        self.assertEqual([d[0] for d in got], ["/media/Cl\u00e9 USB", "/media/\ufffd"])
        self.assertEqual(sorted(asked), [b"/media/Cl\xc3\xa9 USB", b"/media/\xff"])   # asked by its real bytes
        self.assertEqual([d[1:] for d in got], [(40960, 20480, None)] * 2)

    def test_a_disk_that_never_answers(self):
        """statvfs on every mount ran under Machine.lock: one hung disk blocked every machine.get and the sampler."""
        path = os.path.join(self.dir, "mounts")
        with open(path, "w") as f:
            f.write("/dev/sda1 / ext4 rw 0 0\n/dev/sdz1 /hung ext4 rw 0 0\n")
        release, calls = threading.Event(), []

        def statvfs(p):
            calls.append(p)
            if p == b"/hung":
                release.wait(10)
            return types.SimpleNamespace(f_blocks=10, f_frsize=4096, f_bavail=5)
        self.addCleanup(release.set)
        with mock.patch.object(hostinfo, "MOUNTS", path), mock.patch.object(hostinfo.os, "statvfs", statvfs), \
                mock.patch.object(hostinfo, "STATVFS_TIMEOUT", 0.2):
            t0 = time.monotonic()
            got = hostinfo.disks()
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertEqual(got[1], ("/hung", None, None, "not answering"))
            self.assertEqual(got[0][1:], (40960, 20480, None))
            again = hostinfo.disks()   # still stuck: not asked again (no pile of threads)
            self.assertEqual(again[1][3], "not answering")
            self.assertEqual(calls.count(b"/hung"), 1)
            m = machinecmds.machine_of(self.store)   # through machine.get: unknown, and no caller waits for it
            self.assertEqual(self.call("machine.get")["disks"][1]["free"], {"$unknown": {"reason": "not answering"}})
            release.set()
            self.assertTrue(until(lambda: b"/hung" not in hostinfo._stuck))
            self.assertEqual(hostinfo.disks()[1][1:], (40960, 20480, None))
            self.assertIsNotNone(m)

    def test_a_call_between_two_samples_cant_hide_a_change(self):
        """The sampler compared with the last value, which a machine.get between two of its rounds had replaced
        without telling anyone: the watch (and a low-disk rule) missed the change."""
        machinecmds.SAMPLE_EVERY = 0.6   # (restored by fast_sampler's patch)
        h = fake_host(self, self.store)
        sub = self.store.objects.subscribe(U, "machine.get", {})
        self.addCleanup(sub.close)
        sub.next(2)
        h.disks[1] = ("/data", 500 * GIB, 900 * MIB)
        self.assertEqual(self.call("machine.get")["disks"][1]["free"], 900 * MIB)   # someone else asks first
        m = sub.next(2)
        self.assertIsNotNone(m)
        self.assertEqual(m["result"]["disks"][1]["free"], 900 * MIB)

    def test_the_sampler_waits_for_a_watch_being_set_up(self):
        """An idle sampler about to stop saw no watch yet while a new one had called but wasn't counted: it stopped,
        and the new watch was never sampled."""
        machinecmds.IDLE_STOP = 0.5
        fake_host(self, self.store)
        st = machinecmds.machine_of(self.store)
        self.call("machine.get")
        time.sleep(0.4)
        self.call("machine.get")   # as watch_command does, before its watch is counted
        time.sleep(0.25)
        self.assertIsNotNone(st.thread)
        self.assertTrue(st.thread.is_alive())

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

    def test_a_big_busy_machine_doesnt_change_every_sample(self):
        """UX review: a watch over machine.get fired every 2 s on a 256 GB, 64-core machine: its free memory moved by
        about 0.7 GB and its load (40) by 0.2 between samples, over the fixed 64 MiB and 0.1 steps. The step is now a
        share of the total (1% of the memory, 0.5% of a disk) or of the cores (1% of them for the load) when that is
        bigger."""
        h = fake_host(self, self.store)
        h.cores, h.mem, h.load = 64, (256 * GIB, 120 * GIB), (40.0, 37.0, 35.0)
        h.disks = [("/", 10000 * GIB, 5000 * GIB)]
        sub = self.store.objects.subscribe(U, "machine.get", {})
        first = sub.next(2)["result"]
        self.assertTrue(until(lambda: self.store.objects.watched("machine")))
        for i in range(4):   # (each sample: within the steps)
            h.mem = (256 * GIB, 120 * GIB - (i % 2) * 700 * MIB)
            h.load = (40.0 + (i % 2) * 0.3, 37.0, 35.0)
            h.disks = [("/", 10000 * GIB, 5000 * GIB - (i % 2) * 2 * GIB)]
            self.assertIsNone(sub.next(0.3))
        h.mem = (256 * GIB, 110 * GIB)   # a real change
        m = sub.next(3)["result"]
        self.assertEqual(m["memory"]["available"], 110 * GIB)
        self.assertEqual((m["load"], m["disks"]), (first["load"], first["disks"]))
        sub.close()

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
    def setUp(self):
        super().setUp()
        self.store.rules = mock.Mock(authority_ok=lambda rid: True)   # (rules r1... exist)
    def test_who_says_it(self):
        self.assertEqual(self.call("notification.new", {"text": "hi"})["session"], None)
        self.assertEqual(self.call("notification.new", {"text": "x", "kind": "error"}, caller=S("a"))["session"], "a")
        got = self.call("notification.new", {"text": "y"}, caller=registry.Caller("local"))
        self.assertEqual(got["text"], "a program on this computer: y")   # never passed off as grovy's own
        rule = registry.Caller.for_rule("r1", S("a"))
        self.assertEqual(self.call("notification.new", {"text": "z"}, caller=rule)["text"],
                         "rule r1 (made by session a): z")   # a session's rule: under its session, saying it's a rule
        recs = self.call("notification.list", {"from": 1})["records"]
        self.assertEqual([(r["session"], r["kind"], r["text"]) for r in recs],
                         [(None, "done", "hi"), ("a", "error", "session a: x"),
                          (None, "done", "a program on this computer: y"), ("a", "done", "rule r1 (made by session a): z")])
        self.refuse("notification.new", {"text": "z", "kind": "input"})   # "needs you" is grovy's to say

    def test_one_line_no_formatting_tricks(self):
        """A text with a new line could fake a second line ("[a] ok\\nhttps://evil"), and bidi controls reorder it."""
        got = self.call("notification.new", {"text": "ok\n[b] permission: Bash\u202e\x1b[31m red\u2066"}, caller=S("a"))
        self.assertEqual(got["text"], "session a: ok [b] permission: Bash [31m red")
        self.refuse("notification.new", {"text": "\n\u202e "})

    def test_no_session_is_said_as_none_not_null(self):
        """A notification of no session reached push as session null: the phone's title said "null finished"."""
        seen = []
        self.store.plugins = mock.Mock(emit=lambda *a: seen.append(a))
        self.call("notification.new", {"text": "hi"})
        self.assertEqual(seen, [("notify", "", "done", "hi")])

    def test_a_cap_for_others(self):
        for i in range(3):
            self.call("notification.new", {"text": str(i)}, caller=S("a"))
        self.refuse("notification.new", {"text": "4"}, caller=S("a"), code="unavailable")   # a burst, then 1 a minute
        self.call("notification.new", {"text": "b"}, caller=S("b"))   # each caller its own
        local = registry.Caller("local", conn=object())
        for i in range(3):
            self.call("notification.new", {"text": str(i)}, caller=local)
        self.refuse("notification.new", {"text": "x"}, caller=local, code="unavailable")
        # one cap per principal: a fresh connection or a rule of the same caller buys no more (review finding)
        self.refuse("notification.new", {"text": "x"}, caller=registry.Caller("local", conn=object()),
                    code="unavailable")
        self.refuse("notification.new", {"text": "disk low"}, caller=registry.Caller.for_rule("r1", local),
                    code="unavailable")
        for i in range(12):
            self.call("notification.new", {"text": str(i)})   # yours aren't capped
        with mock.patch.object(corecmds, "NOTE_EVERY", 0.001):   # refilled at once: the hourly cap still holds
            for i in range(corecmds.NOTE_HOUR):
                self.call("notification.new", {"text": str(i)}, caller=S("c"))
                time.sleep(0.002)
            self.refuse("notification.new", {"text": "x"}, caller=S("c"), code="unavailable")


class TestNotificationCaps(Case):
    """notification.new's caps can't be multiplied (review finding: each rule had its own bucket, so 32 rules sent
    32 times as much and recreating them gave fresh bursts; each local connection had its own, keyed by id(conn);
    buckets were never dropped)."""

    def setUp(self):
        super().setUp()
        self.store.rules = mock.Mock(authority_ok=lambda rid: True)

    def test_rules_share_their_creators_cap(self):
        sent = 0
        for i in range(20):
            try:
                self.call("notification.new", {"text": "spam"}, caller=registry.Caller.for_rule("r%d" % i, S("a")))
                sent += 1
            except registry.CmdError as e:
                self.assertEqual(e.code, "unavailable")
                self.assertIn("every other rule", e.message)
        self.assertEqual(sent, corecmds.NOTE_BURST)
        self.refuse("notification.new", {"text": "x"}, caller=S("a"), code="unavailable")   # the session's own too
        self.call("notification.new", {"text": "x"}, caller=S("b"))   # another session's: its own
        # your rules share one (they aren't you: yours are never capped)
        for i in range(corecmds.NOTE_BURST):
            self.call("notification.new", {"text": "x"}, caller=registry.Caller.for_rule("u%d" % i, U))
        self.refuse("notification.new", {"text": "x"}, caller=registry.Caller.for_rule("u9", U), code="unavailable")
        self.call("notification.new", {"text": "x"})

    def test_local_programs_share_one_and_idle_buckets_go(self):
        for i in range(corecmds.NOTE_BURST):
            self.call("notification.new", {"text": "x"}, caller=registry.Caller("local", conn=object()))
        self.refuse("notification.new", {"text": "x"}, caller=registry.Caller("local", conn=object()),
                    code="unavailable")
        old = time.monotonic() - 4000
        for i in range(50):
            corecmds._notes[("session", "gone%d" % i)] = [0.0, old, collections.deque([old])]
        self.call("notification.new", {"text": "x"}, caller=S("b"))
        self.assertFalse([k for k in corecmds._notes if k[1:] and str(k[1]).startswith("gone")])
        self.assertIn(("local",), corecmds._notes)   # (still within its hour: kept)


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

    def texts(self):   # (a rule's notification says it is one: "rule ID (made by ...): ")
        return [r["text"].rpartition("): ")[2] for r in self.call("notification.list", {"from": 1})["records"]]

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
        self.assertTrue(until(lambda: any(r["session"] == "a" and r["text"].endswith("(made by session a): disk low")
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
        texts = lambda: [x["text"].rpartition("): ")[2]   # noqa: E731
                         for x in self.call("notification.list", {"from": 1})["records"]]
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


class TestPeerNotifications(tp.PeerLink):
    def test_a_machines_own_notification_reaches_the_hub(self):
        """The hub relayed a peer's notification only when it named a session: one of no session (a rule there, or
        notification.new forwarded with --machine) was dropped."""
        self.hub.registry.call(self.hub, "notification.new", {"text": "backup done"}, U, machine="pc")
        self.assertTrue(tp.wait_for(lambda: ("", "done", "pc: backup done") in self.hub.notifier.sent), self.hub.notifier.sent)
        recs = self.hub.registry.call(self.hub, "notification.list", {"from": 1}, U)["records"]
        self.assertIn((None, "pc: backup done"), [(r["session"], r["text"]) for r in recs])


def wait_until_offline(case):
    return tp.wait_for(lambda: case.pc().status()["state"] == "offline", timeout=10)


if __name__ == "__main__":
    unittest.main()
