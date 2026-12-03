"""Idle: stops sessions that have been idle for a while (the Idle extension, off until switched on in ⚙ → Extensions).

A session is stopped (its conversation stays resumable) only when, at that moment, it is idle or in error, has no
background command or subagent, no request waiting for an answer (permission, AskUserQuestion, ExitPlanMode) and no
prompt in flight, and nothing happened for the configured time (default 30 minutes, 1 to 1440). The checks are Store's
(`stop_if_quiet`), repeated under its lock right before the stop. Other computers' sessions are never touched.

Routes: GET config, POST config {minutes}. The setting is kept in config.json in the plugin's data folder.
"""
import json
import os
import threading
import time

DEFAULT_MINUTES, MIN_MINUTES, MAX_MINUTES = 30, 1, 1440
SWEEP_EVERY = 60   # seconds between looks at the sessions


def load_minutes(path):
    try:
        with open(path, encoding="utf-8") as f:
            m = json.load(f)["minutes"]
    except (OSError, ValueError, KeyError, TypeError):
        return DEFAULT_MINUTES
    return m if type(m) is int and MIN_MINUTES <= m <= MAX_MINUTES else DEFAULT_MINUTES


def sweep(grovy, minutes):
    """One pass: stop each local session that has been quiet for `minutes`. Returns the names stopped."""
    stopped = []
    for s in grovy.sessions():
        if s.get("machine") or s["state"] == "exited":
            continue
        code, _ = grovy.stop_if_quiet(s["name"], minutes * 60, f"idle for {minutes} min")
        if code == 200:
            grovy.log(f"stopped {s['name']}: idle for {minutes} min")
            stopped.append(s["name"])
    return stopped


def setup(grovy):
    path = os.path.join(grovy.data_dir(), "config.json")

    @grovy.route("GET", "config")
    def get(request):
        return {"minutes": load_minutes(path), "default": DEFAULT_MINUTES, "min": MIN_MINUTES, "max": MAX_MINUTES}

    @grovy.route("POST", "config")
    def post(request):
        m = (request.body or {}).get("minutes")
        if type(m) is not int or not MIN_MINUTES <= m <= MAX_MINUTES:
            return 400, {"error": f"minutes must be a whole number from {MIN_MINUTES} to {MAX_MINUTES}"}
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"minutes": m}, f)
        return {"minutes": m}

    def loop():
        while True:
            time.sleep(SWEEP_EVERY)
            try:
                if grovy.extension_on("idle"):
                    sweep(grovy, load_minutes(path))
            except Exception as e:   # one bad pass must not end the loop
                grovy.log(f"sweep failed: {type(e).__name__}: {e}")

    threading.Thread(target=loop, name="idle-sweep", daemon=True).start()
