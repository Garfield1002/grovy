"""The Worktrees plugin (plugins/worktrees.py) and the repo facts it and the session list rely on (projects.repo_of)."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from _base import ROOT, TMP, StoreCase
from grovylib import core, plugins, projects


REAL_TRUSTED_PROJECTS = projects.trusted_projects   # WorktreesCase replaces it for the plugin's tests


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
        self.assertIsNone(self.store.summary("a")["repo"])             # under the lock the disk is never read
        projects.refresh_repos([wt, TMP])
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

    def test_worktreeinclude_skips_grovys_own_files_for_others(self):
        """Review of protect.py: with GROVY_HOME in the repository, a session's worktree.new could list grovy/peers.json
        in .worktreeinclude and get the peers' tokens copied where it reads them. Skipped (grovy.protected) unless
        the user makes the worktree."""
        self.write(".gitignore", "grovy/\n", root=self.repo)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "ignore")
        self.write(".worktreeinclude", "grovy/\n")
        self.write("grovy/peers.json", "SECRET")
        mod = sys.modules["grovy_plugin_worktrees"]
        cfg = os.path.join(os.path.realpath(self.repo), "grovy")
        from grovylib import core, protect
        with mock.patch.object(core, "config_dir", lambda: cfg):   # (GROVY_HOME there)
            dest = tempfile.mkdtemp(dir=TMP)
            copied, problems = mod.copy_included(self.repo, dest, protected=protect.protected)
            self.assertEqual(copied, 0)
            self.assertFalse(os.path.exists(os.path.join(dest, "grovy", "peers.json")))
            self.assertTrue(any("grovy's own" in p for p in problems), problems)
            self.assertEqual(mod.copy_included(self.repo, tempfile.mkdtemp(dir=TMP))[0], 1)   # yours: copied

    def test_worktreeinclude_never_copies_through_a_link_in_the_worktree(self):
        """A branch can track `conf -> /elsewhere`; a copy into conf/ must not land there (or make folders there)."""
        self.write(".gitignore", ".env\n")
        self.write("conf/x", "tracked")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "conf")
        outside = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.git("checkout", "-q", "-b", "evil")
        self.git("rm", "-q", "-r", "conf")
        os.symlink(outside, os.path.join(self.repo, "conf"))
        self.git("add", "conf")
        self.git("commit", "-q", "-m", "link")
        self.git("checkout", "-q", "main")
        self.write("conf/.env", "SECRET=1")
        self.write("conf/deep/.env", "SECRET=2")
        self.write(".worktreeinclude", "conf/.env\nconf/deep/.env\n")
        res = self.make("feat", base="evil")
        self.assertEqual(os.listdir(outside), [])
        self.assertEqual(res["copied"], 0)
        self.assertEqual(len(res["problems"]), 2, res["problems"])

    def test_a_link_into_the_repo_is_kept_inside_the_worktree(self):
        self.write(".gitignore", ".env\nlink\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "ignore")
        self.write(".worktreeinclude", "link\n")
        os.symlink(os.path.join(self.repo, "a.txt"), os.path.join(self.repo, "link"))   # absolute, into the main checkout
        wt = self.make("feat")["path"]
        self.assertEqual(os.readlink(os.path.join(wt, "link")), os.path.join(wt, "a.txt"))

    def test_copying_stops_at_the_time_cap(self):
        self.write(".worktreeinclude", ".env\n")
        self.write(".env", "SECRET=1")
        mod = sys.modules["grovy_plugin_worktrees"]
        dest = tempfile.mkdtemp(dir=TMP)
        copied, problems = mod.copy_included(self.repo, dest, seconds=-1)
        self.assertEqual(copied, 0)
        self.assertTrue(any("stopped" in p for p in problems), problems)

    def test_no_worktreeinclude_copies_nothing(self):
        self.write(".env", "SECRET=1")
        res = self.make("feat")
        self.assertEqual((res["copied"], res["problems"]), (0, []))
        self.assertFalse(os.path.exists(os.path.join(res["path"], ".env")))


class TestCreateGuards(WorktreesCase):
    def test_a_tracked_link_on_the_way_doesnt_move_the_worktree_out(self):
        outside = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        os.symlink(outside, os.path.join(self.repo, ".claude"))
        self.git("add", ".claude"); self.git("commit", "-q", "-m", "link")
        code, res = self.call("POST", "create", {"path": self.repo, "name": "feat"})
        self.assertEqual(code, 409, res)
        self.assertIn("is a link", res["error"])
        self.assertEqual(os.listdir(outside), [])

    def test_a_place_grovy_would_never_offer_is_refused(self):
        tmp = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.config(path=os.path.join(tmp, "{name}"))
        with mock.patch.dict(os.environ, {"TMPDIR": tmp}):
            code, res = self.call("POST", "create", {"path": self.repo, "name": "feat"})
        self.assertEqual(code, 400, res)
        self.assertEqual(os.listdir(tmp), [])

    def test_no_time_left_skips_the_copy_and_says_so(self):
        self.write(".worktreeinclude", ".env\n")
        self.write(".env", "SECRET=1")
        mod = sys.modules[next(m for m in sys.modules if m.endswith("worktrees") and hasattr(sys.modules[m], "CREATE_SECONDS"))]
        with mock.patch.object(mod, "CREATE_SECONDS", 0):
            res = self.make("feat")
        self.assertEqual(res["copied"], 0)
        self.assertIn("not copied", res["problems"][0])


class TestRemove(WorktreesCase):
    def remove(self, path, **kw):
        return self.call("POST", "remove", dict({"path": path}, **kw))

    def look(self, path):
        """What the sheet shows: the risks and the token of exactly those files (sent back with Remove)."""
        code, res = self.remove(path, check=True)
        self.assertEqual(code, 200, res)
        return {"confirm": res["risks"], "seen": res["seen"]}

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
        self.assertEqual(self.remove(wt, confirm={"uncommitted": 1})[0], 409)   # the count alone isn't a look
        code, res = self.remove(wt, **self.look(wt))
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
        code, res = self.remove(wt, **self.look(wt), delete_branch=True)
        self.assertEqual(code, 200, res)
        self.assertFalse(os.path.exists(wt))
        self.assertIn("feat", self.git("branch", "--format=%(refname:short)"))     # never force-deleted
        self.assertIn("not fully merged", res["branch_kept"])

    def test_a_detached_head_commit_is_a_distinct_risk(self):
        wt = self.make("feat")["path"]
        self.git("checkout", "-q", "--detach", cwd=wt)
        self.write("c.txt", "c", root=wt)
        self.git("add", ".", cwd=wt)
        self.git("commit", "-q", "-m", "Nowhere", cwd=wt)
        code, res = self.remove(wt, check=True)
        self.assertEqual((code, res["risks"]), (200, {"detached": 1}))
        code, res = self.remove(wt)
        self.assertEqual((code, res["risks"]), (409, {"detached": 1}))
        self.assertEqual(self.remove(wt, **self.look(wt))[0], 200)

    def test_the_consent_is_for_the_risks_that_were_shown(self):
        wt = self.make("feat")["path"]
        self.write("one.txt", "1", root=wt)
        shown = self.look(wt)
        self.write("two.txt", "2", root=wt)                         # appeared after the user looked: they saw 1
        code, res = self.remove(wt, **shown)
        self.assertEqual((code, res["risks"]), (409, {"uncommitted": 2}))
        self.assertTrue(os.path.exists(os.path.join(wt, "two.txt")))
        self.assertEqual(self.remove(wt, confirm=True)[0], 409)     # nor does a bare "yes" count
        self.assertEqual(self.remove(wt, force=True)[0], 409)       # the old flag is gone
        self.assertEqual(self.remove(wt, **self.look(wt))[0], 200)

    def test_the_consent_is_for_those_files_not_just_as_many(self):
        wt = self.make("feat")["path"]
        self.write("one.txt", "1", root=wt)
        shown = self.look(wt)
        os.remove(os.path.join(wt, "one.txt"))
        self.write("other.txt", "new work", root=wt)                # same count, another file: not what they saw
        code, res = self.remove(wt, **shown)
        self.assertEqual((code, res["risks"]), (409, {"uncommitted": 1}))
        self.assertTrue(os.path.exists(os.path.join(wt, "other.txt")))

    def test_unknown_is_a_risk_not_clean(self):
        wt = self.make("feat")["path"]
        self.git("config", "filter.x.clean", "cat")                 # git status would run it: not counted, not trusted
        code, res = self.remove(wt)
        self.assertEqual((code, res["risks"]), (409, {"uncommitted": "unknown"}))
        self.assertTrue(os.path.exists(wt))
        self.assertEqual(self.remove(wt, **self.look(wt))[0], 200)

    def test_ignored_files_are_a_risk_unless_they_are_the_copies_of_the_worktreeinclude(self):
        self.write(".worktreeinclude", ".env\n")
        self.write(".env", "SECRET=1")
        wt = self.make("feat")["path"]
        self.assertEqual(self.remove(wt, check=True)[1]["risks"], {})            # an untouched copy: nothing lost
        self.write(".env", "EDITED", root=wt)
        self.write("node_modules/x.js", "js", root=wt)
        self.write("node_modules/y/z.js", "js", root=wt)          # a wholly ignored folder counts once
        self.assertEqual(self.remove(wt, check=True)[1]["risks"], {"ignored": 2})
        code, res = self.remove(wt)
        self.assertEqual(code, 409)
        self.assertTrue(os.path.exists(os.path.join(wt, ".env")))
        self.assertEqual(self.remove(wt, **self.look(wt))[0], 200)

    def test_a_copied_folder_counts_only_what_changed_in_it(self):
        self.write(".worktreeinclude", ".venv/\n")
        self.write(".venv/a.cfg", "a")
        self.write(".venv/lib/b.py", "b")
        wt = self.make("feat")["path"]
        self.assertEqual(self.remove(wt, check=True)[1]["risks"], {})            # untouched copies
        self.write(".venv/lib/b.py", "edited", root=wt)
        self.write(".venv/lib/new.py", "new", root=wt)
        self.assertEqual(self.remove(wt, check=True)[1]["risks"], {"ignored": 2})

    def test_a_session_started_here_blocks_even_after_it_moved_away(self):
        wt = self.make("feat")["path"]
        with self.store.lock:
            self.store.sessions["a"].update(cwd=TMP, start_cwd=wt, state="idle")
        code, res = self.remove(wt, confirm={})
        self.assertEqual((code, res["sessions"]), (409, ["a"]))

    def test_an_issues_worktree_is_left_to_issues(self):
        wt = self.make("feat")["path"]
        self.store.issues["a"] = {"branch": "feat", "base": "main", "root": self.repo, "worktree": wt}
        self.assertEqual(self.remove(wt, confirm={})[0], 409)
        self.assertEqual(self.remove(wt, check=True)[0], 409)
        self.assertTrue(os.path.exists(wt))
        by = {w["name"]: w for w in self.call("GET", "list", {"path": self.repo})[1]["worktrees"]}
        self.assertTrue(by["feat"]["issue"])

    def test_a_repos_own_config_cannot_run_programs(self):
        marker = os.path.join(tempfile.mkdtemp(dir=TMP), "ran")
        script = os.path.join(tempfile.mkdtemp(dir=TMP), "fsmon")
        with open(script, "w") as f:
            f.write(f"#!/bin/sh\ntouch {marker}\nexit 0\n")
        os.chmod(script, 0o755)
        self.make("feat")
        self.git("config", "core.fsmonitor", script)
        self.assertEqual(self.call("GET", "list", {"path": self.repo})[0], 200)
        self.assertFalse(os.path.exists(marker), "core.fsmonitor ran")

    def test_a_running_session_blocks_even_a_confirmed_removal(self):
        wt = self.make("feat")["path"]
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = os.path.join(wt)
            self.store.sessions["a"]["state"] = "idle"
        code, res = self.remove(wt, confirm={})
        self.assertEqual((code, res["sessions"]), (409, ["a"]))
        self.assertTrue(os.path.exists(wt))
        with self.store.lock:
            self.store.sessions["a"]["state"] = "exited"
        self.assertEqual(self.remove(wt, confirm={})[0], 200)

    def test_only_linked_worktrees_of_a_trusted_repo_can_be_removed(self):
        self.assertEqual(self.remove(self.repo, confirm={})[0], 400)               # the main checkout
        self.assertEqual(self.remove(TMP, confirm={})[0], 400)                     # not a repo
        self.assertEqual(self.remove("relative")[0], 400)
        self.assertEqual(self.remove(os.path.join(self.repo, "nope"))[0], 400)
        stranger = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.git("init", "-q", "-b", "main", cwd=stranger)
        self.git("commit", "-q", "--allow-empty", "-m", "x", cwd=stranger)
        far = os.path.join(tempfile.mkdtemp(dir=TMP), "w")
        self.git("worktree", "add", "-q", "-b", "w", far, cwd=stranger)            # a repo grovy does not trust
        self.assertEqual(self.remove(far, confirm={})[0], 400)
        self.assertTrue(os.path.exists(far))

    def test_without_main_or_master_the_default_is_the_main_checkouts_branch(self):
        self.git("branch", "-m", "main", "trunk")
        self.make("aaa")                                          # sorts before trunk: must not become the default
        self.assertEqual(self.call("GET", "list", {"path": self.repo})[1]["default"], "trunk")

    def test_a_checked_out_submodule_is_a_risk(self):
        sub = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.git("init", "-q", "-b", "main", cwd=sub)
        self.write("s.txt", "s", root=sub)
        self.git("add", ".", cwd=sub); self.git("commit", "-q", "-m", "s", cwd=sub)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", sub, "mod")
        self.git("commit", "-q", "-m", "mod")
        wt = self.make("feat")["path"]
        self.git("-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", cwd=wt)
        self.write("mod/s.txt", "work in the submodule", root=wt)
        self.write(".env", "x", root=wt)                           # another risk would make the removal forced
        self.assertEqual(self.remove(wt, check=True)[1]["risks"], {"ignored": 1, "submodules": 1})

    def test_a_locked_worktree_is_refused_not_called_safe(self):
        wt = self.make("feat")["path"]
        self.git("worktree", "lock", wt)
        code, res = self.remove(wt, check=True)
        self.assertEqual(code, 409)
        self.assertIn("locked", res["error"])

    def test_a_branch_with_no_commit_yet_can_be_checked(self):
        wt = self.make("feat")["path"]
        self.git("checkout", "-q", "--orphan", "fresh", cwd=wt)
        code, res = self.remove(wt, check=True)
        self.assertEqual(code, 200, res)

    def test_a_detached_commit_another_branch_keeps_is_not_lost(self):
        wt = self.make("feat")["path"]
        self.git("checkout", "-q", "--detach", cwd=wt)
        self.write("c.txt", "c", root=wt); self.git("add", ".", cwd=wt); self.git("commit", "-q", "-m", "c", cwd=wt)
        self.git("branch", "keeper", cwd=wt)
        self.assertEqual(self.remove(wt, check=True)[1]["risks"], {})

    def test_the_default_branch_is_never_deleted(self):
        far = os.path.join(tempfile.mkdtemp(dir=TMP), "w")
        self.git("checkout", "-q", "-b", "side")
        self.git("worktree", "add", "-q", far, "main")
        code, res = self.remove(far, delete_branch=True)
        self.assertEqual(code, 200, res)
        self.assertIn("default branch", res["branch_kept"])
        self.assertIn("main", self.git("branch", "--format=%(refname:short)"))


class TestTrust(WorktreesCase):
    """A linked worktree of a trusted repo is trusted (Claude Code 2.1.332), and nothing that merely looks like one."""
    def trust(self, *paths):
        p = mock.patch.object(projects, "_claude_projects", lambda: {x: {"hasTrustDialogAccepted": True} for x in paths})
        p.start()
        self.addCleanup(p.stop)

    def test_a_linked_worktree_of_a_trusted_repo_is_trusted_and_a_stranger_is_not(self):
        wt = self.make("feat")["path"]
        stranger = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.git("init", "-q", "-b", "main", cwd=stranger)
        self.git("commit", "-q", "--allow-empty", "-m", "x", cwd=stranger)
        far = os.path.join(tempfile.mkdtemp(dir=TMP), "w")
        self.git("worktree", "add", "-q", "-b", "w", far, cwd=stranger)
        self.trust(self.repo)
        self.assertTrue(projects.folder_trusted(wt))
        self.assertFalse(projects.folder_trusted(far))

    def test_trusted_projects_lists_worktrees_anywhere_on_disk(self):
        elsewhere = os.path.join(tempfile.mkdtemp(dir=TMP), "far")
        self.git("worktree", "add", "-q", "-b", "far", elsewhere)
        self.trust(self.repo)
        with mock.patch.dict(os.environ, {"TMPDIR": "/nonexistent-tmp"}):   # the test folders are under /tmp
            self.assertIn(os.path.realpath(elsewhere), REAL_TRUSTED_PROJECTS())

    def test_a_forged_git_file_is_not_trusted(self):
        wt = self.make("feat")["path"]
        self.trust(self.repo)
        admin = os.path.join(self.repo, ".git", "worktrees", "feat")
        forged = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.write(".git", "gitdir: " + os.path.join(self.repo, ".git", "worktrees", "anything") + "\n", root=forged)
        self.assertFalse(projects.folder_trusted(forged))             # no such admin directory
        other = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        self.write(".git", "gitdir: " + admin + "\n", root=other)
        self.assertFalse(projects.folder_trusted(other))              # a real one, but it points back at `feat`
        self.assertTrue(projects.folder_trusted(wt))

    def test_a_fifo_named_git_does_not_block(self):
        d = os.path.realpath(tempfile.mkdtemp(dir=TMP))
        os.mkfifo(os.path.join(d, ".git"))
        out = []
        t = threading.Thread(target=lambda: out.append((projects.repo_of(d), projects.folder_trusted(d))), daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive(), "reading a FIFO .git blocked")

    def test_a_relative_backlink_is_resolved(self):
        wt = self.make("feat")["path"]
        admin = os.path.join(self.repo, ".git", "worktrees", "feat")
        with open(os.path.join(admin, "gitdir"), "w") as f:   # worktree.useRelativePaths (git 2.48)
            f.write(os.path.relpath(os.path.join(wt, ".git"), admin) + "\n")
        self.assertEqual(projects._linked_worktrees(self.repo), [wt])
        self.assertEqual(projects._main_repo(wt), self.repo)


class TestPage(StoreCase):
    def test_grouping_and_the_new_session_step(self):
        """tests/worktrees_check.js: orderSessions with the extension's sessionGroup, and the step, in plain node."""
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        r = subprocess.run(["node", os.path.join(ROOT, "tests", "worktrees_check.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PASS clustered", r.stdout)
        # each command the extension called, with arguments its schema takes
        from grovylib import schema
        cmds = json.loads(next(l for l in r.stdout.splitlines() if l.startswith("CMDS "))[5:])
        self.assertTrue(cmds)
        with mock.patch("sys.stderr", io.StringIO()):
            plugins.Plugins(self.store, "/nonexistent", builtin=plugins.BUILTIN_DIR).load()
        for name, args in cmds:
            schema.validate(self.store.registry.get(name).args, args)


class TestReviewFixes(WorktreesCase):
    def test_create_returns_a_realpath_even_through_a_symlink(self):
        real = tempfile.mkdtemp(dir=TMP)
        link = os.path.join(tempfile.mkdtemp(dir=TMP), "link")
        os.symlink(real, link)
        self.config(path=link + "/{name}")
        self.assertEqual(self.make("sym")["path"], os.path.join(os.path.realpath(real), "sym"))

    def test_a_refused_create_leaves_the_repo_untouched(self):
        self.git("branch", "taken")
        wt = self.make("other")["path"]
        self.git("checkout", "-q", "taken", cwd=wt)          # `taken` is now checked out elsewhere
        before = self.read(self.repo, ".git", "info", "exclude")
        self.config(path=self.repo + "/wt-{name}")   # a new in-repo location, so an exclude line would be new
        code, _ = self.call("POST", "create", {"path": self.repo, "name": "taken"})
        self.assertNotEqual(code, 200)
        self.assertEqual(self.read(self.repo, ".git", "info", "exclude"), before)
        self.assertFalse(os.path.exists(os.path.join(self.repo, "wt-taken")))

    def test_per_repo_keys_are_normalised(self):
        other = tempfile.mkdtemp(dir=TMP)
        self.config(repos={self.repo + "/": other + "/{name}"})
        self.assertEqual(self.make("k")["path"], os.path.join(os.path.realpath(other), "k"))

    def test_main_of_worktree(self):
        wt = self.make("m")["path"]
        self.assertEqual(projects.main_of_worktree(wt), self.repo)
        self.assertIsNone(projects.main_of_worktree(self.repo))

    def test_plugin_api_reads_the_disk_before_taking_the_lock(self):
        projects._repo_cache.clear()
        self.store.sessions["a"]["cwd"] = self.repo
        held = []
        real = projects.repo_of
        def spy(cwd, cached=False):
            held.append((cached, self.store.lock._is_owned()))
            return real(cwd, cached=cached)
        with mock.patch.object(projects, "repo_of", spy):
            plugins.Api(self.host, "t").sessions()
        self.assertTrue(held)
        self.assertEqual([h for h in held if not h[0] and h[1]], [])   # no uncached read under the lock


class TestListNeverHangs(StoreCase):
    def test_a_hung_folder_costs_the_list_half_a_second_once(self):
        release = threading.Event()
        calls = []

        def hung(cwds):
            calls.append(1)
            release.wait(10)
        self.addCleanup(release.set)
        with self.store.lock:
            self.store.sessions["a"]["cwd"] = "/hung/mount"
        with mock.patch.object(projects, "refresh_repos", hung):
            t0 = time.monotonic()
            self.store.list_sessions()
            self.store.list_sessions()
            took = time.monotonic() - t0
        self.assertLess(took, 3)
        self.assertEqual(len(calls), 1)                            # no second stuck thread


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


class TestWorktreeCommands(WorktreesCase):
    """worktrees.list / .new / .remove: the routes' own functions, as commands; removing is yours alone."""

    def cmd(self, name, args, caller=None):
        from grovylib import registry
        return self.store.registry.call(self.store, name, args, caller or registry.Caller.user())

    def test_list_new_remove(self):
        from grovylib import registry
        self.assertNotIn("worktrees", self.host.warnings)
        made = self.cmd("worktrees.new", {"path": self.repo, "name": "feat"}, registry.Caller("session", "a"))
        self.assertTrue(os.path.isdir(made["path"]))
        listed = self.cmd("worktrees.list", {"path": self.repo})
        code, old = self.call("GET", "list", {"path": self.repo})
        self.assertEqual((code, listed), (200, old))
        self.assertEqual([w["name"] for w in listed["worktrees"]], ["feat"])
        # relative to where the command runs, like any path argument
        rel = registry.Caller("session", "a", cwd=os.path.dirname(self.repo))
        self.assertEqual(self.cmd("worktrees.list", {"path": os.path.basename(self.repo)}, rel)["repo"], self.repo)
        self.write("new.txt", "wip", root=made["path"])
        with self.assertRaises(registry.CmdError) as c:   # yours alone, whatever the grants say
            self.cmd("worktrees.remove", {"path": made["path"], "check": True}, registry.Caller("session", "a"))
        self.assertEqual(c.exception.code, "denied")
        with self.assertRaises(registry.CmdError) as c:   # what would be lost comes back as the error's data
            self.cmd("worktrees.remove", {"path": made["path"]})
        self.assertEqual((c.exception.code, c.exception.data["risks"]), ("conflict", {"uncommitted": 1}))
        look = self.cmd("worktrees.remove", {"path": made["path"], "check": True})
        self.cmd("worktrees.remove", {"path": made["path"], "confirm": look["risks"], "seen": look["seen"]})
        self.assertFalse(os.path.exists(made["path"]))
        with self.assertRaises(registry.CmdError) as c:
            self.cmd("worktrees.list", {"path": TMP})
        self.assertEqual(c.exception.code, "invalid")


class TestWorktreeCommandFixes(WorktreesCase):
    """Second review: option-like names, and a repository's hooks and filters never run for anyone but the user."""

    def cmd(self, name, args, caller=None):
        from grovylib import registry
        return self.store.registry.call(self.store, name, args, caller or registry.Caller.user())

    def test_a_base_like_an_option_is_refused(self):
        self.git("update-ref", "refs/heads/--force", "HEAD")
        code, res = self.call("POST", "create", {"path": self.repo, "name": "nb", "base": "--force"})
        self.assertEqual(code, 400, res)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".claude", "worktrees", "nb")))

    def test_no_hooks_or_filters_for_a_session(self):
        from grovylib import registry
        marker = os.path.join(TMP, f"hook-ran-{os.getpid()}-{id(self)}")
        hook = os.path.join(self.repo, ".git", "hooks", "post-checkout")
        with open(hook, "w") as f:
            f.write(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(hook, 0o755)
        self.git("config", "core.hooksPath", os.path.dirname(hook))   # (over a global hooksPath of the machine's)
        s = registry.Caller("session", "a")
        self.cmd("worktrees.new", {"path": self.repo, "name": "mine"}, s)
        self.assertFalse(os.path.exists(marker))   # a session's worktree: the repository's hook didn't run
        self.cmd("worktrees.new", {"path": self.repo, "name": "yours"})
        self.assertTrue(os.path.exists(marker))    # the user's, as any checkout of a trusted repo
        self.git("config", "filter.x.smudge", "cat")
        with self.assertRaises(registry.CmdError) as c:
            self.cmd("worktrees.new", {"path": self.repo, "name": "filtered"}, s)
        self.assertEqual(c.exception.code, "conflict")


if __name__ == "__main__":
    unittest.main()
