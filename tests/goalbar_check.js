// Runs inside the page at a wide viewport, synchronously at end of body (before the page's async refresh). Shows
// the goal banner together with the floating header controls and checks the banner's text and its Clear button
// both stay clear of the pill/steps/menu cluster in the top-right corner. Paints a full-screen verdict (green ok /
// red fail) that stays on top of any later re-render, read by TestGoalBarBrowser via _png_first_pixel.
function verdict(bad) {
  const v = document.createElement("pre");
  v.id = "verdict";
  v.style.cssText = "position:fixed;inset:0;z-index:2147483647;margin:0;padding:8px;font-size:12px;background:" +
    (bad.length ? "#ff0000" : "#00ff00");
  v.textContent = bad.length ? bad.join("\n") : "ok";
  document.body.append(v);
}
try {
  document.body.classList.remove("home");   // the banner only shows in a session view, never on the home route
  // a long goal and a wide pill (background runs): the worst case for the corner
  renderGoal({name: "x", state: "working", background: 9,
    goal: "the MD and TeX editor should have enough features, ergonomics and polish for me to prefer grovy to vscode or overleaf"});
  const pill = document.getElementById("pill"), menu = document.getElementById("menu"),
        steps = document.getElementById("steps");
  pill.classList.remove("hidden"); menu.classList.remove("hidden"); steps.classList.remove("hidden");
  document.getElementById("ptext").textContent = "working · 9 running";
  fitGoalbar();   // (a MutationObserver does this in the page, asynchronously)
  const bad = [], bar = document.getElementById("goalbar");
  const gt = bar.querySelector(".gt").getBoundingClientRect();
  const gx = bar.querySelector(".gx").getBoundingClientRect();
  // leftmost edge of the floating control cluster (pill, and the two buttons)
  const ctrl = Math.min(pill.getBoundingClientRect().left, steps.getBoundingClientRect().left,
                        menu.getBoundingClientRect().left);
  if (!matchMedia("(min-width: 1000px)").matches) bad.push("viewport is not the wide layout");
  if (!(gx.width > 0)) bad.push("Clear button has no size (banner hidden?)");
  if (gx.right > ctrl + 0.5) bad.push("Clear button overlaps the header controls (" + gx.right + " > " + ctrl + ")");
  if (gt.right > ctrl + 0.5) bad.push("goal text overlaps the header controls (" + gt.right + " > " + ctrl + ")");
  verdict(bad);
} catch (e) { verdict(["threw: " + e.message]); }
