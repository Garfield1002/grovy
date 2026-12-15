"""Session states, their labels, and the timing rules around them."""


DELIVERY_ACTIVITY = {None: "sending prompt from web", "compact": "compacting conversation",
                     "clear": "clearing conversation", "goal": "setting a goal"}
QUEUED_ACTIVITY = "prompt sent, waiting for Claude to read it (at its next tool call)"
COMMAND_TIMEOUT = 600    # /clear, /compact: their receipt is SessionStart, sent only once they finish

INPUT_STATES = ("idle", "error")  # states in which we will type into the session

LABELS = {"working": "working", "needs_input": "waiting on a terminal dialog", "starting": "starting",
          "unknown": "in an unknown state"}
STATE_RANK = {"needs_input": 0, "error": 1, "unknown": 2, "working": 3, "starting": 4, "idle": 5, "exited": 6}


def session_order(s):
    """How the session list is sorted: waiting on you first, then by state, then the most recently active."""
    return (STATE_RANK.get(s["state"], 9) if not s["pending_permissions"] else -1, -(s["last_event"] or 0))
