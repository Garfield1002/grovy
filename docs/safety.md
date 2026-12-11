# Safety

[← README](../README.md)

- **You need the login link.** The page needs a secret token; without it, nothing is visible. Only expose grovy on
  a home network or VPN you trust: it uses plain HTTP unless you turn on [HTTPS](setup.md#https).
- **Nothing is approved without you.** Your own Claude permission settings keep applying. In a Terminal session, if you
  don't answer on the phone, Claude's normal question in the terminal is still there. An SDK session has no terminal, so
  its question waits for you with no time limit: nothing is ever allowed or denied for you.
- **Trusted folders only.** SDK sessions skip Claude's own "do you trust this folder?" question, so grovy asks for you
  instead: sessions start only in folders you've trusted, and `grovy new` asks before trusting a new one (the same trust
  Claude records for itself). A folder's hooks and tools run as soon as the session starts, so only trust code you'd run.
- **grovy only touches the sessions it started.** Your other Claude windows and tmux sessions are left alone.
- **Pages are sandboxed.** Claude can publish pages but can't share them; only you can, from the phone. Pages can't
  see grovy or your login, or send data out (one exception, and other limits, in [`DESIGN.md`](DESIGN.md)).
- **Another computer** joins over SSH with a key that can only keep the connection open, but treat a joined PC as
  trusted all the same ([details](setup.md#another-computer)).

The full security model is in [`DESIGN.md`](DESIGN.md).
