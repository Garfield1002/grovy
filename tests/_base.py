"""Unit + integration tests. Run: python3 -m unittest discover -s tests -v

No API key needed: integration tests use a fake `claude` (a shell loop) inside real tmux,
on a private tmux server socket (-L) so your own tmux sessions are never touched.
"""
import atexit
import base64
import collections
import io
import ipaddress
import json
import random
import re
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix="grovy-test-", dir="/tmp")  # short path: AF_UNIX limit
# Removed when the run ends, pass or fail: each run leaves thousands of files, and /tmp is a tmpfs with few inodes
# (189 leftover runs once filled it, and every test that writes a file failed). A kill -9 still leaves it behind.
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
# Run inside a grovy session or its service, the environment carries GROVY_TLS=off, GROVY_PORT, ... that change what the
# code does (GROVY_TLS=off alone failed every TestHttps test). Start from none of them (the same goes for GROVY_DEBUG and any
# other knob under the prefix); GROVY_FAST is the runner's, and is read below.
for _k in [k for k in os.environ if k.startswith(("GROVY_", "CCS_")) and k != "GROVY_FAST"]:
    del os.environ[_k]
os.environ["GROVY_STATE_DIR"] = os.path.join(TMP, "state")
# Never let a test reach the real ~/.local/state (default_state_dir() migrates ~/.local/state/ccs on first use).
os.environ["XDG_STATE_HOME"] = os.path.join(TMP, "xdg")
# Nor the user's own custom.css / custom.js / instructions.md.
os.environ["XDG_CONFIG_HOME"] = os.path.join(TMP, "xdg-config")
# Nor ~/.local/share (setup's bash completion).
os.environ["XDG_DATA_HOME"] = os.path.join(TMP, "xdg-data")
# Nor the user's own ~/.claude (plugins, skills, settings): commands_for reads them.
os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(TMP, "claude-config")
# Nor the user's git config: commit.gpgsign alone made every test commit ~0.8s (and tests depend on a machine's setup).
os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
os.environ["GIT_CONFIG_SYSTEM"] = os.devnull
for _k in ("AUTHOR", "COMMITTER"):                      # an identity for the code's own `git rebase`/`commit`
    os.environ[f"GIT_{_k}_NAME"], os.environ[f"GIT_{_k}_EMAIL"] = "Tester", "t@example.org"
os.environ.pop("BASH_COMPLETION_USER_DIR", None)
import grovy  # noqa: E402
import grovyd  # noqa: E402
from grovylib import appearance, peers, plugins, claude, cleanup, client, cli, completion, remote, graft, setupflow, tui, tunnel, update, commands, core, hook, install, issues, live, manage, newproject, notify, oom, pages, perms, projects, prompts, scriptlib, sessions, sidequery, states, steps, store, tls, tmuxctl, uploads  # noqa: E402
# Paths fixed when grovy's modules load, from the real home: never let a test reach the real ~/.ssh or systemd units.
graft.KEY = os.path.join(TMP, "home-ssh", "grovy_tunnel")
graft.UNIT = os.path.join(TMP, "home-units", "grovy-tunnel.service")
setupflow.UNIT = os.path.join(TMP, "home-units", "grovy.service")

# Fast inner loop: GROVY_FAST=1 skips the heavy classes that spawn real subprocesses (tmux, a TLS server, a
# headless browser) or peer daemons, leaving the in-memory Store/unit tests. The full suite still runs by default.
FAST = os.environ.get("GROVY_FAST", "") not in ("", "0")
slow = unittest.skipIf(FAST, "slow integration test (GROVY_FAST set)")


def ev(name, **kw):
    return {"hook_event_name": name, "session_id": kw.pop("sid", "S1"), **kw}



class StoreCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.live = {"a": "%1", "b": "%2"}
        self.pasted = []
        self.resubmits = []   # Enter pressed again on a dropped prompt (Prompts._watch_submit); never real tmux
        self.store = store.Store(self.dir, tmux_live=lambda: dict(self.live),
                                paste=lambda n, t, *a, **k: self.pasted.append((n, t)),
                                resubmit=lambda n, t: self.resubmits.append((n, t)) and False)
        self.reg = mock.patch.object(sessions, "registry", lambda: {"a": {"cwd": "/a"}, "b": {"cwd": "/b"}})
        self.reg.start()
        self.store.reconcile()

    def tearDown(self):
        self.reg.stop()

    def wait_pasted(self, n):
        for _ in range(100):
            if len(self.pasted) >= n:
                return
            time.sleep(0.01)

