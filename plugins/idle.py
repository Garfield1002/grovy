"""Idle: stops sessions that have been idle for a while (the Idle extension, off until switched on in ⚙ → Extensions).

A session is stopped (its conversation stays resumable) only when, at that moment, it is idle or in error, has no
background command or subagent, no request waiting for an answer (permission, AskUserQuestion, ExitPlanMode) and no
prompt in flight, and nothing happened for the configured time (default 30 minutes, 1 to 1440). The checks are Store's
(`stop_if_quiet`), repeated under its lock right before the stop. Other computers' sessions are never touched.
Switching the extension on starts a fresh clock: nothing is stopped until it has been on for the whole timeout, so
there is time to set the timeout first. Not seen by grovy, so not counted as activity: work Claude scheduled for
later (/loop, cron, Monitor) and a terminal someone is looking at.

Routes: GET config, POST config {minutes}. The timeout is the machine setting "idle.minutes" (Api.setting, also
changed from ⚙ → Machines on another machine); None while its file is unusable, which pauses the sweep.
"""
import threading
import time

DEFAULT_MINUTES, MIN_MINUTES, MAX_MINUTES = 30, 1, 1440
SWEEP_EVERY = 60   # seconds between looks at the sessions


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


def due(on_since, minutes, now):
    """Whether a pass may stop anything: the extension has been on for the whole timeout."""
    return on_since is not None and minutes is not None and now - on_since >= minutes * 60


def setup(grovy):
    @grovy.route("GET", "config")
    def get(request):
        return {"minutes": grovy.setting("idle.minutes") or DEFAULT_MINUTES, "default": DEFAULT_MINUTES,
                "min": MIN_MINUTES, "max": MAX_MINUTES}

    @grovy.route("POST", "config")
    def post(request):
        m = (request.body or {}).get("minutes")
        if type(m) is not int or not MIN_MINUTES <= m <= MAX_MINUTES:
            return 400, {"error": f"minutes must be a whole number from {MIN_MINUTES} to {MAX_MINUTES}"}
        code, res = grovy.set_setting("idle.minutes", m)
        return (200, {"minutes": m}) if code == 200 else (code, res)

    def loop():
        on_since = None
        while True:
            time.sleep(SWEEP_EVERY)
            try:
                if not grovy.extension_on("idle"):
                    on_since = None
                    continue
                on_since = on_since if on_since is not None else time.time()
                minutes = grovy.setting("idle.minutes")
                if due(on_since, minutes, time.time()):
                    sweep(grovy, minutes)
            except Exception as e:   # one bad pass must not end the loop
                grovy.log(f"sweep failed: {type(e).__name__}: {e}")

    threading.Thread(target=loop, name="idle-sweep", daemon=True).start()
