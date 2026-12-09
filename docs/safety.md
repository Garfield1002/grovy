# Safety

[← README](../README.md)

- **You need the login link.** The page needs a secret token; without it, nothing is visible. Only expose grovy on
  a home network or VPN you trust: it uses plain HTTP unless you turn on [HTTPS](setup.md#https).
- **Nothing is approved without you.** If you don't answer on the phone, Claude's normal question in the terminal is
  still there. Your own Claude permission settings keep applying.
- **A session can't act as you.** Each session talks to grovy on its own private channel, and only the phone counts
  as you: what only you may decide (like a request waiting for your OK) is answered there, never from a terminal.
  You can also make sessions ask you before some grovy commands ([grants](guide.md#grants)). grovy's commands never
  let anyone but you read or change grovy's own settings and state (your grants, plugins, login token); your other
  secrets (`~/.ssh`...) are yours to protect with grants. Code running as you can
  still get around this: Claude's own permission prompts are the real boundary.
- **Sessions can run programs through grovy** (`exec`), and a program can do anything you can: a session that may
  run programs has your full power. Grovy's other limits on it (its own grants, the block on reaching your local
  network, hidden secret values) are not boundaries once it can run programs. So sessions may by default, except a
  session in a container (or one grovy can't tell about, or one such a session started), a session you gave
  [grants](guide.md#grants) of its own unless they allow `exec.new` by name, rules a session made, and other
  computers (only you may run programs on a joined PC). Grants are rules for grovy's commands, not a sandbox: a
  session with grants of its own still has Claude's tools and the grovy commands you left it; only a container
  keeps a session from your power. To stop a session running programs, deny `exec.new` for it;
  denying one program (`exec.new(/usr/bin/rm)`) is easy to get round (a copy, `sh -c`), so it is a convenience only.
- **grovy only touches the sessions it started.** Your other Claude windows and tmux sessions are left alone.
- **Pages are sandboxed.** Claude can publish pages but can't share them; only you can, from the phone. Pages can't
  see grovy or your login, or send data out (one exception, and other limits, in [`DESIGN.md`](DESIGN.md)).
- **Another computer** joins over SSH with a key that can only keep the connection open, but treat a joined PC as
  trusted all the same ([details](setup.md#another-computer)).

The full security model is in [`DESIGN.md`](DESIGN.md).
