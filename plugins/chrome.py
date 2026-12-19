"""Claude in Chrome (the Chrome extension): New session's "Claude in Chrome" tick starts claude with `--chrome`, so the
session (an SDK one too) has the Chrome extension's browser tools. All the plugin does is name the flag the page may
ask for; the flag is remembered with the session's own, so resume and Update keep it.
"""


def setup(grovy):
    grovy.session_flag("chrome", "--chrome")
