"""An SDK session's settings from the phone: model, effort, permission mode (the pickers). Part of Store."""
from . import claude, core, sdkrun

EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODES = ("default", "acceptEdits", "plan", "auto")   # not dontAsk or bypassPermissions: nothing is approved unasked


class SdkSettings:
    """Each change is a control request to the session's runner (sdkrun.py), made outside the lock (a runner can take
    seconds to answer). Claude validates only some of them (a bogus effort is accepted and ignored), so they are checked
    here against what claude itself listed for the session, plus grovy's own short list (claude.MODELS)."""

    def _sdk_target(self, name):
        with self.lock:
            s = self.sessions.get(name)
            if not s:
                return 404, "unknown session"
            if s.get("kind") != "sdk":
                return 409, "only SDK sessions have these settings (a terminal session has them in its own terminal)"
            if s["state"] == "exited":
                return 409, "the session has exited"
        return 200, None

    def sdk_settings(self, name):
        """What the pickers show: the current values and what can be chosen, as the runner has them from claude."""
        name = self._canon(name)
        code, why = self._sdk_target(name)
        if code != 200:
            return code, why
        try:
            i = sdkrun.info(name)
        except RuntimeError as e:
            return 409, str(e)
        cur = next((m for m in i["models"] if m.get("resolvedModel") == i.get("model")), None)
        efforts = [e for e in EFFORTS if e in (cur or {}).get("supportedEffortLevels", EFFORTS)] \
            if cur is None or cur.get("supportsEffort") else []
        models = [{"value": m["value"], "name": m.get("displayName") or m["value"],
                   "description": m.get("description") or "", "resolved": m.get("resolvedModel")}
                  for m in i["models"] if m["value"] != "default"]   # (null resets to the account default, not to the launch model)
        # A Claude Code older than a model doesn't list it, but takes its full id.
        listed = {x for m in models for x in (m["value"], m["resolved"])}
        models = [{"value": id_, "name": label, "description": "Not listed by this Claude Code version", "resolved": id_}
                  for id_, label in claude.MODELS if id_ not in listed] + models
        return 200, {"models": models,
                     "model": i.get("model"), "efforts": efforts, "effort": i.get("effort"),
                     "modes": [m for m in MODES if m != "auto" or cur is None or cur.get("supportsAutoMode")],
                     "mode": i.get("mode"),
                     # Fast mode can't be switched here: claude's own answer in the SDK is "not available" (verified)
                     "fast": {"on": bool(i.get("fast")), "reason": i.get("fast_reason"), "can_set": False}}

    def sdk_set(self, name, body):
        """Change settings: body {model: VALUE} / {effort: LEVEL} / {mode: MODE}. 200 with the new settings."""
        name = self._canon(name)
        if not isinstance(body, dict):
            return 400, "expected an object"
        asked = [k for k in ("model", "effort", "mode", "fast") if k in body]
        if len(asked) != 1:
            return 400, "give exactly one of model, effort, mode"
        key, val = asked[0], body[asked[0]]
        if key == "fast":
            return 409, "fast mode can't be switched in an SDK session: claude doesn't offer it to the Agent SDK"
        code, why = self._sdk_target(name)
        if code != 200:
            return code, why
        code, cur = self.sdk_settings(name)
        if code != 200:
            return code, cur
        if key == "model":
            if val not in [m["value"] for m in cur["models"]]:
                return 400, "unknown model"
            req = {"subtype": "set_model", "model": val}
        elif key == "effort":
            if val not in cur["efforts"]:
                return 400, "this model has no such effort level"
            req = {"subtype": "apply_flag_settings", "settings": {"effortLevel": val}}
        else:
            if val not in cur["modes"]:
                return 400, "this session can't use that permission mode"
            req = {"subtype": "set_permission_mode", "mode": val}
        try:
            sdkrun.command(name, {"op": "control", "request": req})
        except RuntimeError as e:
            return 409, core.clip(str(e), 300)
        with self.lock:
            self._record(name, "Settings", {key: val})
        self.publish(name)
        code, now = self.sdk_settings(name)
        return (200, now) if code == 200 else (200, {key: val})   # (applied: a failed re-read isn't a failed change)
