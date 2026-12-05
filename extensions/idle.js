// Idle: stops sessions that have been idle for a while (default 30 minutes). Off until switched on in ⚙ → Extensions.
// Idle means Claude is waiting for you, in error, or finished, with no background command, no subagent and no question
// or plan waiting for your answer. A stopped session can be resumed (＋ → Resume); the stop shows in its history.
//
// A built-in extension that uses only window.grovy; the stopping is done by plugins/idle.py (/api/x/idle/...).
// With other machines connected (a gateway, or a trunk with grafts) the entry opens ⚙ → Machines instead: the timeout
// and the switch are each machine's own, set there; the stopping always runs on the machine that has the sessions.
grovy.extension("idle", grovy => {
  const {h} = grovy;
  grovy.menu("Idle timeout", async () => {
    // Machines turned off: a gateway has nothing local to show (openMachine says so); a trunk keeps its own sheet
    if (grovy.machines().some(m => !m.local) && (grovy.trunkOnly || grovy.canOpenMachine())) return grovy.openMachine();
    if (grovy.trunkOnly) return grovy.say("No machine is connected to this trunk yet.");
    let c;
    try { c = await grovy.api("/api/x/idle/config"); } catch (e) { return grovy.say("Couldn't read the setting: " + e.message); }
    const input = h("input", {type: "number", min: c.min, max: c.max, step: 1, value: c.minutes, style: "width:6em"});
    grovy.sheet(h("p", {style: "margin:4px 0 12px"}, "Stop a session after it has been idle for (minutes):"), input,
      h("div", {style: "display:flex;gap:10px;margin-top:16px"},
        h("button", {class: "btn", onclick: async () => {
          try {
            const r = await grovy.api("/api/x/idle/config", {minutes: Number(input.value)});
            grovy.closeSheet();
            grovy.say(`Sessions idle for ${r.minutes} minutes will be stopped.`);
          } catch (e) { grovy.say("Not saved: " + e.message); }
        }}, "Save"),
        h("button", {class: "btn", onclick: grovy.closeSheet}, "Close")));
  }, {where: "home", sub: "Auto-stop idle sessions"});
}, {about: "Auto-stop idle sessions"});
