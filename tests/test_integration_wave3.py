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



class TestHubSide(StoreCase):
    def test_prompt_ids_route_by_machine(self):
        from grovylib import peercmds
        self.assertIn("grovy:prompt", peercmds.ROUTED)

    def test_the_hub_refuses_what_the_peer_always_refuses_before_asking(self):
        from grovylib import peercmds
        src = open(os.path.join(ROOT, "grovylib", "peercmds.py")).read()
        i = src.index("def forward(")
        j = src.index("typed_deny(reg, store, caller, name, args, resources)", i)
        self.assertIn("refusal(reg, name, args, caller)", src[i:j])   # checked before any grant decision or ask
        k = src.index("def refusal(")
        self.assertIn("grants.NOT_FORWARDED", src[k:src.index("\ndef ", k + 1)])

    def test_the_hint_names_only_nouns_claude_can_use(self):
        with open(os.path.join(ROOT, "grovyd.py")) as f:
            self.assertIn("if not st.registry.get(n).user_only", f.read())


if __name__ == "__main__":
    unittest.main()
