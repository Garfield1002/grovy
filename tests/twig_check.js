// Runs extensions/twig.js (the page's twig evaluator) on the conformance cores tests/test_twig.py sends on stdin:
// [{core, input?, env?, fuel?}, ...] -> [result JSON, ...] on stdout. No DOM: twig.js is plain code.
"use strict";
const fs = require("fs"), path = require("path"), vm = require("vm");
globalThis.window = globalThis;
vm.runInThisContext(fs.readFileSync(path.join(__dirname, "..", "extensions", "twig.js"), "utf8"), {filename: "twig.js"});
const cases = JSON.parse(fs.readFileSync(0, "utf8"));
const out = cases.map(c => {
  try {
    const ok = window.grovyTwig.run(c.core, c);
    return {ok, text: window.grovyTwig.dumps(ok)};
  } catch (e) {
    return {threw: String(e && e.stack || e)};
  }
});
process.stdout.write(JSON.stringify(out));
