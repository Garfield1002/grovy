"""Phase 7 merged: what another machine may not do here (7a's NOT_FORWARDED meets 7c's commands)."""
from _base import *  # noqa: F401,F403
from grovylib import grants, registry  # noqa: E402


class TestNotForwarded(StoreCase):
    def test_a_forwarded_caller_cant_start_or_drive_a_claude_here(self):
        fwd = registry.Caller("peer:hub/session:x", via="peer")
        for name in ("session.new", "session.resume", "session.restart", "session.rename", "prompt.send",
                     "prompt.side.send", "rule.new"):
            self.assertIn(name, grants.NOT_FORWARDED)
            self.assertEqual(self.store.registry.get(name) is not None, True, name)   # a real command on twig
            decision, why = self.store.registry.decide(self.store, fwd, name, [])
            self.assertEqual(decision, "deny", (name, why))

    def test_the_user_forwarded_by_a_hub_still_may(self):
        decision, _ = self.store.registry.decide(self.store, registry.Caller.user(), "session.new", [])
        self.assertEqual(decision, "allow")


if __name__ == "__main__":
    unittest.main()
