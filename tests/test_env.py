"""The env plugin (plugins/env.py) through the registry: who and where grovyd runs, its variables (secret values only
to the user), and which program a name runs."""
from _base import *  # noqa: F401,F403
from _base import StoreCase  # noqa: F401
from grovylib import core, grants, registry  # noqa: E402

U = registry.Caller.user()
L = registry.Caller("local", cwd="/")
PEER = registry.Caller("peer:hub/session:a")


def S(name):
    return registry.Caller("session", name)


def write_grants(obj):
    p = grants.path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(obj, f)


class EnvCase(StoreCase):
    def setUp(self):
        super().setUp()
        with mock.patch("sys.stderr", io.StringIO()):
            self.store.plugins = plugins.Plugins(self.store, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()
        self.addCleanup(lambda: os.path.exists(grants.path()) and os.unlink(grants.path()))
        self.d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.bin1, self.bin2 = os.path.join(self.d, "bin1"), os.path.join(self.d, "bin2")
        for b in (self.bin1, self.bin2):
            os.makedirs(b)
            self.prog(b, "tool")
        self.prog(self.bin2, "only2")
        with open(os.path.join(self.bin1, "notexec"), "w") as f:
            f.write("x")
        os.symlink(os.path.join(self.bin2, "only2"), os.path.join(self.bin1, "alias"))
        env = {"PATH": f"{self.bin1}:{self.bin2}:relative/bin::{self.d}/missing", "GROVY_TEST_SECRET": "s3cr3t",
               "LANG": "C.UTF-8", "LC_TIME": "C"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)

    def prog(self, folder, name):
        p = os.path.join(folder, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(p, 0o755)

    def call(self, name, args=None, caller=L):
        return self.store.registry.call(self.store, name, args or {}, caller)

    def err(self, name, args=None, caller=L):
        with self.assertRaises(registry.CmdError) as c:
            self.call(name, args, caller)
        return c.exception


class TestEnv(EnvCase):
    def test_get(self):
        g = self.call("env.get")
        self.assertEqual(g["uid"], os.getuid())
        self.assertEqual(g["os"]["system"], os.uname().sysname)
        self.assertEqual(g["host"], socket.gethostname())
        self.assertEqual([p["dir"] for p in g["path"]],
                         [self.bin1, self.bin2, "relative/bin", "", f"{self.d}/missing"])
        self.assertEqual([p["exists"] for p in g["path"]], [True, True, False, False, False])
        self.assertIn("refused", g["path"][2])
        self.assertAlmostEqual(g["time"]["now"], time.time(), delta=5)
        self.assertIsInstance(g["time"]["utc_offset"], int)
        self.assertEqual(self.call("command.get", {"name": "env.get"})["read"], True)

    def test_secret_values_only_to_the_user(self):
        for caller in (L, S("a"), PEER):
            v = self.call("env.var.get", {"name": "GROVY_TEST_SECRET"}, caller)
            self.assertEqual((v["value"], v["hidden"]), (None, True), caller.principal)
            lst = {x["name"]: x for x in self.call("env.var.list", {}, caller)}
            self.assertEqual(lst["GROVY_TEST_SECRET"]["value"], None)
            self.assertEqual(lst["LANG"]["value"], "C.UTF-8")   # plain ones show
            self.assertEqual(lst["LC_TIME"]["value"], "C")
            self.assertNotIn("s3cr3t", json.dumps(self.call("env.var.list", {}, caller)))
        self.assertEqual(self.call("env.var.get", {"name": "GROVY_TEST_SECRET"}, U)["value"], "s3cr3t")
        self.assertEqual(self.err("env.var.get", {"name": "GROVY_NOT_SET_HERE"}).code, "not_found")
        w = self.call("env.var.list", {"where": '_.name.starts_with("LC_")'})
        self.assertEqual([x["name"] for x in w], ["LC_TIME"])

    def test_which(self):
        g = self.call("env.program.get", {"name": "tool"})
        self.assertEqual(g["path"], os.path.join(self.bin1, "tool"))
        self.assertEqual([m["path"] for m in g["matches"]], [os.path.join(b, "tool") for b in (self.bin1, self.bin2)])
        a = self.call("env.program.get", {"name": "alias"})
        self.assertEqual((a["path"], a["canonical"]), (os.path.join(self.bin1, "alias"),
                                                       os.path.join(self.bin2, "only2")))
        self.assertEqual(self.err("env.program.get", {"name": "notexec"}).code, "not_found")
        self.assertEqual(self.err("env.program.get", {"name": "nope-xyz"}).code, "not_found")
        for bad in ("a/b", "..", "/bin/sh"):
            self.assertEqual(self.err("env.program.get", {"name": bad}).code, "invalid")
        names = {x["name"]: x["path"] for x in self.call("env.program.list")}
        self.assertEqual(names, {"tool": os.path.join(self.bin1, "tool"), "alias": os.path.join(self.bin1, "alias"),
                                 "only2": os.path.join(self.bin2, "only2")})

    def test_grovys_own_folders_on_path_are_not_looked_into_but_by_you(self):
        own = os.path.join(os.path.realpath(core.config_dir()), "bin-for-test")
        os.makedirs(own, exist_ok=True)
        self.prog(own, "owntool")
        with mock.patch.dict(os.environ, {"PATH": own}):
            self.assertEqual(self.err("env.program.get", {"name": "owntool"}, S("a")).code, "not_found")
            self.assertEqual(self.call("env.program.list", {}, S("a")), [])
            self.assertIn("refused", self.call("env.get", {}, S("a"))["path"][0])
            self.assertEqual(self.call("env.program.get", {"name": "owntool"}, U)["path"], own + "/owntool")

    def test_grants_deny(self):
        write_grants({"deny": ["env.var.*"]})
        self.assertEqual(self.err("env.var.list", {}, S("a")).code, "denied")
        self.assertEqual(self.call("env.program.get", {"name": "tool"}, S("a"))["name"], "tool")


if __name__ == "__main__":
    unittest.main()
