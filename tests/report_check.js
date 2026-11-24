// The filed-issue message (index.html reportParts/reportNode/attNode), driven in a real browser: tests/test_grovy.py
// TestReportBrowser adds this to a copy of index.html (fetch stubbed) and screenshots it in headless Firefox. The
// top-left pixel says the verdict: green when every check passed; red otherwise, with the failures listed.
//
// Regression: the inline screenshot had no reserved size, so loading it grew the bubble — a reflow that slid anything
// painted over it out of place. The report carries its capture viewport, so the screenshot's box is reserved from it.
document.addEventListener("DOMContentLoaded", () => {
 const R = []; const ok = (name, c, extra = "") => R.push((c ? "PASS " : "FAIL ") + name + (c ? "" : " " + extra));

 const SHOT = "/tmp/grovy-1/attachments/.report/20260101-000000-abcd-screenshot.png";
 const text = "Make this bigger\n\n---\n" + REPORT_HEAD +
   "\nScreen: #/s/x  (grovy)\nSession \"x\" — state working" +
   "\nScreenshot of the screen as it was, the paint in translucent red (read it): " + SHOT +
   "\nViewport: 360×673 @3x · theme nature · dark";

 const parts = reportParts(text);
 ok("parsed as a report", !!parts, String(parts));
 ok("note split off", parts && parts.note === "Make this bigger", parts && JSON.stringify(parts.note));
 ok("screenshot path found", parts && parts.shot === SHOT, parts && parts.shot);
 ok("viewport shape parsed", parts && parts.shape && parts.shape.w === 360 && parts.shape.h === 673,
    parts && JSON.stringify(parts.shape));

 // attNode with a shape reserves the box: the img carries width/height so layout doesn't jump when it loads.
 const withShape = attNode(SHOT, {w: 360, h: 673});
 const i1 = withShape.querySelector("img");
 ok("shaped node is an image", !!i1, withShape.outerHTML.slice(0, 120));
 ok("img width reserved", i1 && i1.getAttribute("width") === "360", i1 && i1.getAttribute("width"));
 ok("img height reserved", i1 && i1.getAttribute("height") === "673", i1 && i1.getAttribute("height"));

 // Without a shape (an ordinary attachment of unknown size) nothing is reserved — unchanged behaviour.
 const noShape = attNode(SHOT);
 const i2 = noShape.querySelector("img");
 ok("plain img has no reserved width", i2 && !i2.hasAttribute("width"), i2 && i2.getAttribute("width"));

 // reportNode wires the shape through to the inline screenshot.
 const node = reportNode(parts, h("span", {class: "st in"}, "now"), text);
 const i3 = node.querySelector(".attimg img");
 ok("reportNode screenshot reserved", i3 && i3.getAttribute("width") === "360" && i3.getAttribute("height") === "673",
    i3 && i3.outerHTML.slice(0, 120));

 const bad = R.filter(r => !r.startsWith("PASS"));
 const v = document.createElement("pre"); v.id = "verdict";
 v.style.cssText = "position:fixed;inset:0;z-index:2147483647;margin:0;padding:8px;font-size:12px;background:" + (bad.length ? "#ff0000" : "#00ff00");
 v.textContent = bad.length ? bad.join("\n") : "ok"; document.body.append(v);
});
