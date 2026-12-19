// Claude in Chrome: a "Claude in Chrome" tick in ＋ → New session (the session starts with `--chrome`, so claude has the
// Chrome extension's browser tools, SDK sessions included). A built-in extension that uses only window.grovy; the flag
// itself is registered by plugins/chrome.py. Turn it off in ⚙ → Extensions to hide the tick.
grovy.extension("chrome", grovy => {
  grovy.newSessionOption("chrome", "Claude in Chrome");
}, {about: "A Claude in Chrome tick in New session, for the browser tools"});
