// The report screenshot (extensions/report.js clonePage), driven in a real browser: tests/test_frontend.py
// TestReportCaptureBrowser inlines report.js into a copy of index.html (fetch stubbed) and screenshots it in
// headless Firefox. The top-left pixel says the verdict: green when the check passed, red otherwise.
//
// Regression: clonePage rasterizes a DOM clone inside an <svg><foreignObject>, where every CSS animation restarts
// from its 0% keyframe — so a just-opened sheet (animation:popin, from{opacity:0}) was captured invisible over an
// undimmed page. clonePage now injects a <style id="report-still"> that freezes animations/transitions, so the
// serialized clone must carry it. (Checking the *picture* can't work here: headless Firefox won't rasterize a
// foreignObject, which is why the report ships "no screenshot" on such browsers — so we assert the serialized clone.)
addEventListener("DOMContentLoaded", () => {
 let captured = "";
 const orig = XMLSerializer.prototype.serializeToString;
 XMLSerializer.prototype.serializeToString = function (node) { const s = orig.call(this, node); captured = s; return s; };

 // open a sheet so the clone includes the popin-animated panel, then fire Report (Alt+R) -> clonePage()
 grovy.sheet(grovy.h("h2", {}, "New issue"), grovy.h("div", {class: "lbl"}, "The issue"));
 document.dispatchEvent(new KeyboardEvent("keydown", {key: "r", code: "KeyR", altKey: true, bubbles: true, cancelable: true}));

 const R = [], ok = (name, c, extra = "") => R.push((c ? "PASS " : "FAIL ") + name + (c ? "" : " " + extra));
 ok("clonePage ran", captured.length > 0, captured.length + "");
 ok("clone freezes animations", /id="report-still"/.test(captured) && /animation:\s*none\s*!important/.test(captured),
    captured.slice(0, 200));

 const bad = R.filter(r => !r.startsWith("PASS"));
 // clear the report overlay and the sheet so nothing covers the verdict's top-left pixel
 const overlay = document.getElementById("grovy-report"); if (overlay) overlay.remove();
 try { closeSheet(); } catch (e) {}
 const v = document.createElement("pre"); v.id = "verdict";
 v.style.cssText = "position:fixed;inset:0;z-index:2147483647;margin:0;padding:8px;font-size:12px;background:" + (bad.length ? "#ff0000" : "#00ff00");
 v.textContent = bad.length ? bad.join("\n") : "ok"; document.documentElement.append(v);   // escape the app's stacking context
});
