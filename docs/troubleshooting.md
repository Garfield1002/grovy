# Troubleshooting

[← README](../README.md)

| what you see | what to do |
|---|---|
| a session stays "starting" (Terminal session) | Claude is asking whether to trust the folder: `grovy attach NAME` and answer |
| `grovy attach` says there is no terminal | it's an SDK session: use the page or phone. For a real terminal, start it with `grovy new --tui` |
| fast mode is greyed out | not available in SDK sessions; use a Terminal session |
| a `/command` is refused | it only works in a terminal (the message says the grovy way, e.g. Rename, Rewind); or Claude doesn't list it for this session, so try `/reload-plugins` |
| `grovy new` refuses a folder | it isn't trusted: add `--trust` (or answer yes), or use `--tui` |
| the link doesn't open on the phone | grovy listens only on the computer: rerun `grovy setup` and pick another address |
| "grovy doesn't know the name …" | open it by IP address, or add the name to `GROVY_HOSTS` |
| the home-screen app says "login needed" | it doesn't share the browser's login (iPhone): paste the login link into the field on that page (⚙ → Login link on a logged-in device copies it) |
| a graft's own page says "managed from its trunk" | by design: use the trunk's page (⚙ → Machines for its settings), or `grovy config` on the graft; `GROVY_GRAFT_UI=1` in its service turns the page back on |
| "claude not found" when starting from the phone | rerun `grovy setup` from a terminal where `claude` works |
| "killed by the out-of-memory killer" | the computer ran out of memory, usually because of a big job; Resume continues. Start heavy jobs with a cap, e.g. `systemd-run --user --scope -p MemoryMax=40G …` |
| "state unknown" | Claude did something the page couldn't follow (e.g. you answered in the terminal); the next send asks first |
| "pc is offline: no tunnel" | on the PC, check that `grovy peer tunnel HUB` runs and what it prints; `grovy peer ls` on the hub |
| a "peers.json: …" line in the session list | the hub's `~/.config/grovy/peers.json` is refused or has a bad entry: fix what the line says (often `chmod 600` it) |
| `grovy peer tunnel` says "remote port forwarding failed" | the hub's sshd forbids it (`AllowStreamLocalForwarding`), or the socket path is wrong: compare with `grovy peer ls` on the hub |
| anything else | `grovy doctor`, then `journalctl --user -u grovy` |
