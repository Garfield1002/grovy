"""The Worktrees plugin (plugins/worktrees.py) and the repo facts it and the session list rely on (projects.repo_of)."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_grovy import ROOT, TMP, StoreCase
from grovylib import core, plugins, projects


class WorktreesCase(StoreCase):
    def git(self, *args, cwd=None):
        env = dict(os.environ, GIT_AUTHOR_NAME="Ada", GIT_AUTHOR_EMAIL="a@x", GIT_COMMITTER_NAME="Ada",
                   GIT_COMMITTER_EMAIL="a@x")
        return subprocess.run(["git", *args], cwd=cwd or self.repo, env=env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def read(self, *parts):
        with open(os.path.join(*parts)) as f:
            return f.read()

    def write(self, rel, text="x", root=None):
        p = os.path.join(root or self.repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def setUp(self):
        super().setUp()
        self.repo = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.cfg = tempfile.mkdtemp(dir=TMP)
        self.git("init", "-q", "-b", "main")
        self.write("a.txt", "one\n")
        self.write("tracked.txt", "tracked\n")
        self.write(".gitignore", ".env\n.venv/\nnode_modules/\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "First")
        for p in (mock.patch.object(projects, "trusted_projects", lambda: [self.repo]),
                  mock.patch.object(core, "config_dir", lambda: self.cfg)):
            p.start()
            self.addCleanup(p.stop)
        with mock.patch("sys.stderr", io.StringIO()):
            self.host = plugins.Plugins(self.store, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()

    def call(self, method, path, args):
        code, body = self.host.handle(method, "worktrees", path, args if method == "GET" else {},
                                      args if method == "POST" else None)
        return code, json.loads(body) if isinstance(body, bytes) else body

    def config(self, **c):
        with open(os.path.join(self.cfg, "worktrees.json"), "w") as f:
            json.dump(c, f)

    def make(self, name, **extra):
        code, res = self.call("POST", "create", dict({"path": self.repo, "name": name}, **extra))
        self.assertEqual(code, 200, res)
        return res


class TestRepoFacts(WorktreesCase):
    def test_repo_of_a_main_checkout_and_a_linked_worktree(self):
        wt = self.make("feat")["path"]
        projects._repo_cache.clear()
        self.assertEqual(projects.repo_of(self.repo), {"root": self.repo, "wt": False, "name": None})
        self.assertEqual(projects.repo_of(os.path.join(wt)), {"root": self.repo, "wt": True, "name": "feat"})
        os.makedirs(os.path.join(wt, "sub"))
        self.assertEqual(projects.repo_of(os.path.join(wt, "sub"))["root"], self.repo)   # a subfolder is in it too
        self.assertIsNone(projects.repo_of(TMP))
        self.assertIsNone(projects.repo_of(None))
        self.assertTrue(projects.is_linked_worktree(wt))
        self.assertFalse(projects.is_linked_worktree(self.repo))

    def test_the_session_summary_says_which_repo_it_is_in(self):
        wt = self.make("feat")["path"]
        projects._repo_cache.clear()
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = wt
            self.store.sessions["b"]["cwd"] = TMP
            self.assertEqual(self.store.summary("a")["repo"], {"root": self.repo, "wt": True, "name": "feat"})
            self.assertIsNone(self.store.summary("b")["repo"])


class TestList(WorktreesCase):
    def test_lists_worktrees_wherever_they_live(self):
        elsewhere = os.path.join(tempfile.mkdtemp(dir=TMP), "far")
        self.git("worktree", "add", "-q", "-b", "far", elsewhere)
        self.make("near")
        self.write("dirty.txt", "x", root=elsewhere)
        code, res = self.call("GET", "list", {"path": self.repo})
        self.assertEqual(code, 200, res)
        by = {w["name"]: w for w in res["worktrees"]}
        self.assertEqual(sorted(by), ["far", "near"])                   # the main checkout is not one of them
        self.assertEqual(by["far"]["branch"], "far")
        self.assertEqual(by["far"]["dirty"], 1)
        self.assertEqual(by["near"]["dirty"], 0)
        self.assertEqual(res["default"], "main")
        self.assertIn("far", res["branches"])
        self.assertEqual(res["main"]["branch"], "main")

    def test_only_a_trusted_main_checkout(self):
        wt = self.make("feat")["path"]
        self.assertEqual(self.call("GET", "list", {"path": wt})[0], 400)                 # a linked worktree
        self.assertEqual(self.call("GET", "list", {"path": TMP})[0], 400)                # not trusted
        self.assertEqual(self.call("GET", "list", {"path": "relative"})[0], 400)
        self.assertEqual(self.call("GET", "list", {})[0], 400)

    def test_location_shows_the_template(self):
        self.assertEqual(self.call("GET", "list", {"path": self.repo})[1]["location"],
                         self.repo + "/.claude/worktrees/{name}")
        self.config(path="~/wts/{repo}/{name}")
        loc = self.call("GET", "list", {"path": self.repo})[1]["location"]
        self.assertEqual(loc, os.path.expanduser("~/wts/") + os.path.basename(self.repo) + "/{name}")


class TestCreate(WorktreesCase):
    def test_default_location_is_in_the_repo_and_kept_out_of_git_status(self):
        res = self.make("feat")
        self.assertEqual(res["path"], os.path.join(self.repo, ".claude", "worktrees", "feat"))
        self.assertEqual(self.git("branch", "--show-current", cwd=res["path"]), "feat")
        self.assertEqual(self.git("status", "--porcelain"), "")           # the main checkout stays clean

    def test_the_location_is_configurable_globally_and_per_repo(self):
        root = tempfile.mkdtemp(dir=TMP)
        self.config(path=root + "/{repo}/{name}")
        self.assertEqual(self.make("one")["path"], os.path.join(root, os.path.basename(self.repo), "one"))
        other = tempfile.mkdtemp(dir=TMP)
        self.config(path=root + "/{repo}/{name}", repos={self.repo: other + "/{name}"})
        self.assertEqual(self.make("two")["path"], os.path.join(other, "two"))        # the repo's own wins

    def test_a_bad_config_is_reported_not_guessed(self):
        self.config(path="{nope}/{name}")
        code, res = self.call("POST", "create", {"path": self.repo, "name": "x"})
        self.assertEqual(code, 400)
        self.assertIn("nope", res["error"])
        self.config(path="relative/{name}")
        self.assertEqual(self.call("POST", "create", {"path": self.repo, "name": "x"})[0], 400)
        with open(os.path.join(self.cfg, "worktrees.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(self.call("POST", "create", {"path": self.repo, "name": "x"})[0], 400)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".claude")))               # nothing was made

    def test_new_branch_comes_off_the_chosen_base(self):
        self.git("checkout", "-q", "-b", "other")
        self.write("o.txt")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "On other")
        self.git("checkout", "-q", "main")
        res = self.make("feat", base="other")
        self.assertTrue(res["created_branch"])
        self.assertTrue(os.path.exists(os.path.join(res["path"], "o.txt")))
        self.assertEqual(self.call("POST", "create", {"path": self.repo, "name": "z", "base": "nope"})[0], 400)
        self.assertEqual(self.make("dflt")["created_branch"], True)                       # no base: the default branch
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".claude", "worktrees", "dflt", "o.txt")))

    def test_an_existing_branch_is_checked_out_not_recreated(self):
        self.git("branch", "old")
        res = self.make("old")
        self.assertFalse(res["created_branch"])
        self.assertEqual(self.git("branch", "--show-current", cwd=res["path"]), "old")
        code, res = self.call("POST", "create", {"path": self.repo, "name": "old", "dest": "x"})   # checked out in `old` now
        self.assertEqual(code, 409)

    def test_names_are_checked(self):
        for bad in ("", "a/b", "../x", "-x", ".x", "a b", "x.lock", "a" * 70, None, 3):
            self.assertEqual(self.call("POST", "create", {"path": self.repo, "name": bad})[0], 400, bad)
        self.make("dup")
        self.git("worktree", "remove", os.path.join(self.repo, ".claude", "worktrees", "dup"))
        os.makedirs(os.path.join(self.repo, ".claude", "worktrees", "dup"))               # a folder is in the way
        self.assertEqual(self.call("POST", "create", {"path": self.repo, "name": "dup"})[0], 409)

    def test_worktreeinclude_copies_the_ignored_files_it_lists(self):
        self.write(".worktreeinclude", ".env\n.venv/pyvenv.cfg\ntracked.txt\nnote.txt\nnode_modules/*\n!node_modules/skip\n")
        self.write(".env", "SECRET=1")                  # ignored and listed: copied
        self.write(".venv/pyvenv.cfg", "home=/x")       # ignored, listed by path: copied
        self.write(".venv/lib/big", "not listed")       # ignored, not listed: left behind
        self.write("note.txt", "untracked")             # listed but neither tracked nor ignored: not carried over
        self.write("node_modules/pkg/index.js", "js")   # a listed directory: its files come
        self.write("node_modules/skip", "negated")
        res = self.make("feat")
        wt = res["path"]
        read = lambda rel: self.read(wt, rel)
        self.assertEqual(read(".env"), "SECRET=1")
        self.assertEqual(read(".venv/pyvenv.cfg"), "home=/x")
        self.assertEqual(read("node_modules/pkg/index.js"), "js")
        self.assertEqual(read("tracked.txt"), "tracked\n")          # git's own copy, untouched
        for rel in (".venv/lib/big", "note.txt", "node_modules/skip"):
            self.assertFalse(os.path.exists(os.path.join(wt, rel)), rel)
        self.assertEqual(res["copied"], 3)
        self.assertEqual(res["problems"], [])

    def test_worktreeinclude_never_overwrites_and_skips_links_that_leave_the_repo(self):
        self.write(".gitignore", ".env\nlink\nlink2\n", root=self.repo)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "ignore")
        self.write(".worktreeinclude", ".env\nlink\nlink2\n")
        self.write(".env", "SECRET=1")
        outside = os.path.join(tempfile.mkdtemp(dir=TMP), "o")
        self.write("o", "outside", root=os.path.dirname(outside))
        os.symlink(outside, os.path.join(self.repo, "link"))               # points out of the repo
        os.symlink("a.txt", os.path.join(self.repo, "link2"))              # points inside it
        res = self.make("feat")
        wt = res["path"]
        self.assertFalse(os.path.lexists(os.path.join(wt, "link")))
        self.assertEqual(os.readlink(os.path.join(wt, "link2")), "a.txt")
        self.assertTrue(any("link" in p and "leaves" in p for p in res["problems"]), res["problems"])
        # a second worktree from a repo whose .env is overwritten in the new one first can't be tested through the
        # route; the guard is the lexists() check, so check it directly
        mod = sys.modules["grovy_plugin_worktrees"]
        keep = os.path.join(wt, ".env")
        os.remove(keep)
        self.write(".env", "MINE", root=wt)
        self.assertEqual(mod.copy_included(self.repo, wt)[0], 0)
        self.assertEqual(self.read(keep), "MINE")

    def test_no_worktreeinclude_copies_nothing(self):
        self.write(".env", "SECRET=1")
        res = self.make("feat")
        self.assertEqual((res["copied"], res["problems"]), (0, []))
        self.assertFalse(os.path.exists(os.path.join(res["path"], ".env")))


class TestRemove(WorktreesCase):
    def remove(self, path, **kw):
        return self.call("POST", "remove", dict({"path": path}, **kw))

    def test_a_clean_merged_worktree_goes_in_one_call_and_its_branch_on_request(self):
        wt = self.make("feat")["path"]
        code, res = self.remove(wt, delete_branch=True)
        self.assertEqual(code, 200, res)
        self.assertFalse(os.path.exists(wt))
        self.assertNotIn("feat", self.git("branch", "--format=%(refname:short)"))
        self.assertIsNone(res["branch_kept"])

    def test_uncommitted_work_needs_a_confirmation_and_changes_nothing_until_then(self):
        wt = self.make("feat")["path"]
        self.write("new.txt", "wip", root=wt)
        code, res = self.remove(wt)
        self.assertEqual(code, 409)
        self.assertEqual(res["risks"], {"uncommitted": 1})
        self.assertTrue(os.path.exists(os.path.join(wt, "new.txt")))
        code, res = self.remove(wt, force=True)
        self.assertEqual(code, 200, res)
        self.assertFalse(os.path.exists(wt))

    def test_unmerged_commits_are_a_risk_and_their_branch_is_kept(self):
        wt = self.make("feat")["path"]
        self.write("c.txt", "c", root=wt)
        self.git("add", ".", cwd=wt)
        self.git("commit", "-q", "-m", "Only here", cwd=wt)
        code, res = self.remove(wt, delete_branch=True)
        self.assertEqual((code, res["risks"]), (409, {"unmerged": 1}))
        self.assertTrue(os.path.exists(wt))
        code, res = self.remove(wt, force=True, delete_branch=True)
        self.assertEqual(code, 200, res)
        self.assertFalse(os.path.exists(wt))
        self.assertIn("feat", self.git("branch", "--format=%(refname:short)"))     # never force-deleted
        self.assertIn("not fully merged", res["branch_kept"])

    def test_a_running_session_blocks_even_a_confirmed_removal(self):
        wt = self.make("feat")["path"]
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = os.path.join(wt)
            self.store.sessions["a"]["state"] = "idle"
        code, res = self.remove(wt, force=True)
        self.assertEqual((code, res["sessions"]), (409, ["a"]))
        self.assertTrue(os.path.exists(wt))
        with self.store.lock:
            self.store.sessions["a"]["state"] = "exited"
        self.assertEqual(self.remove(wt, force=True)[0], 200)

    def test_only_linked_worktrees_of_a_trusted_repo_can_be_removed(self):
        self.assertEqual(self.remove(self.repo, force=True)[0], 400)               # the main checkout
        self.assertEqual(self.remove(TMP, force=True)[0], 400)                     # not a repo
        self.assertEqual(self.remove("relative")[0], 400)
        self.assertEqual(self.remove(os.path.join(self.repo, "nope"))[0], 400)
        stranger = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.git("init", "-q", "-b", "main", cwd=stranger)
        self.git("commit", "-q", "--allow-empty", "-m", "x", cwd=stranger)
        far = os.path.join(tempfile.mkdtemp(dir=TMP), "w")
        self.git("worktree", "add", "-q", "-b", "w", far, cwd=stranger)            # a repo grovy does not trust
        self.assertEqual(self.remove(far, force=True)[0], 400)
        self.assertTrue(os.path.exists(far))

    def test_the_default_branch_is_never_deleted(self):
        far = os.path.join(tempfile.mkdtemp(dir=TMP), "w")
        self.git("checkout", "-q", "-b", "side")
        self.git("worktree", "add", "-q", far, "main")
        code, res = self.remove(far, delete_branch=True)
        self.assertEqual(code, 200, res)
        self.assertIn("default branch", res["branch_kept"])
        self.assertIn("main", self.git("branch", "--format=%(refname:short)"))


class TestPage(unittest.TestCase):
    def test_grouping_and_the_new_session_step(self):
        """tests/worktrees_check.js: orderSessions with the extension's sessionGroup, and the step, in plain node."""
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        r = subprocess.run(["node", os.path.join(ROOT, "tests", "worktrees_check.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PASS clustered", r.stdout)


class TestPeerSummary(unittest.TestCase):
    def test_a_peers_repo_field_is_validated(self):
        from grovylib import peers
        base = {"name": "a", "state": "idle"}
        ok = peers.rewrite_summary("pc", dict(base, repo={"root": "/r/app", "wt": True, "name": "x"}))
        self.assertEqual(ok["repo"], {"root": "/r/app", "wt": True, "name": "x"})
        for bad in (None, "x", {"root": 3}, {"wt": True}, []):
            self.assertIsNone(peers.rewrite_summary("pc", dict(base, repo=bad))["repo"], bad)
        self.assertIsNone(peers.rewrite_summary("pc", base)["repo"])
        odd = peers.rewrite_summary("pc", dict(base, repo={"root": "/r", "wt": "yes", "name": 5, "extra": 1}))
        self.assertEqual(odd["repo"], {"root": "/r", "wt": False, "name": None})


if __name__ == "__main__":
    unittest.main()
