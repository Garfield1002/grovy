// Plan mode: when Claude finishes planning it calls ExitPlanMode, which would otherwise show as a raw JSON card.
// This draws the plan as markdown with Approve and Reject; Reject takes optional feedback that goes to Claude so it
// revises the plan. Written only against window.grovy (grovy.permission); turn it off in ⚙ → Extensions.
grovy.extension("plan-mode", grovy => {
  const {h, md} = grovy;
  grovy.css(`
.plan-body { max-height:50vh; overflow:auto; margin:6px 0 10px; padding:2px 10px; background:var(--code); border-radius:8px; }
.plan-fb { width:100%; box-sizing:border-box; min-height:64px; margin:0 0 8px; padding:8px; border-radius:8px; border:1px solid var(--line); background:var(--card); color:inherit; font:inherit; }`);
  // Select part of the plan and tap Quote: it goes into this card's reject box (opened if need be), not the message box.
  const MAX = 2000;   // perms.MESSAGE_MAX: what the daemon keeps of the feedback
  grovy.on("quote", (block, {text, from}) => {
    const card = from && from.closest ? from.closest(".perm") || from : from;
    const fb = card && card.querySelector && card.querySelector(".plan-fb");
    if (!fb || fb.disabled) return false;
    fb.open();
    // just the selected text, quoted: no "Claude:" line (the box is feedback on the plan, so who wrote it is plain)
    block = text.split("\n").map(l => l.trim() ? "> " + l : ">").join("\n") + "\n\n";
    const had = fb.value, gap = had && !had.endsWith("\n\n") ? (had.endsWith("\n") ? "\n" : "\n\n") : "";
    const room = MAX - had.length - gap.length;
    if (room < 20) return true;   // the box is full: nothing more fits (and the message box isn't the place for it)
    fb.value = had + gap + (block.length > room ? block.slice(0, room - 1).trimEnd() + "…" : block);
    fb.setSelectionRange(fb.value.length, fb.value.length);
    fb.scrollTop = fb.scrollHeight;
    return true;
  });
  grovy.permission("ExitPlanMode", (p, {decide, choose, deciding}) => {
    const plan = p.tool_input && p.tool_input.plan;
    if (typeof plan !== "string") throw new Error("ExitPlanMode has no plan");
    const fb = h("textarea", {class: "plan-fb", placeholder: "What should change? (optional)", maxlength: "2000", hidden: ""});   // 2000: perms.MESSAGE_MAX
    // Claude Code's own "ready to execute?" dialog must be answered (a hook allow doesn't close it): choose() presses
    // its option in the terminal.
    const approve = h("button", {class: "btn allow", onclick: () => choose("auto")}, "Approve (auto mode)");
    const manual = h("button", {class: "btn allow", onclick: () => choose("manual")}, "Approve (review edits)");
    const reject = h("button", {class: "btn deny"}, "Reject");
    fb.open = () => { fb.hidden = false; fb.focus(); reject.textContent = "Send feedback & reject"; };   // also for a quote
    reject.onclick = () => {
      if (fb.hidden) return fb.open();
      decide("deny", fb.value);
    };
    approve.disabled = manual.disabled = reject.disabled = fb.disabled = deciding;
    return [h("div", {class: "h"}, "📝 Claude's plan"), h("div", {class: "plan-body"}, md(plan, {widgets: false})),
      fb, h("div", {class: "row"}, reject), h("div", {class: "row", style: "margin-top:8px"}, manual, approve)];
  });
}, {about: "Claude's plan as a readable card with Approve / Reject + feedback"});
