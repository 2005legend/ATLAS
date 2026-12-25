# 6. Security model and what was tested

## Who can reach what

| Port / service | Reachable from |
|---|---|
| Hermes (Telegram) | Only your Telegram account: pairing approval plus `TELEGRAM_ALLOWED_USERS` |
| Assistant service, VM 1 :8100 | VM 1 itself and your laptop (nftables) |
| Engineering service, VM 1 :8110 | VM 1 itself and your laptop (127.0.0.1 bind + laptop-only rule) |
| Delegation bridge, VM 2 :8000 | VM 1 only, with a bearer token |
| freellmapi, VM 2 :3001 | VM 1 and your laptop (forward chain, since it's a Docker port) |
| Ollama, VM 2 :11434 | VM 1 only |
| Laptop Ollama :11434 | Tailscale addresses only (Windows firewall rule) |
| Reminder worker | Public URL, but everything except `/health` needs the shared secret |
| Dashboard | 127.0.0.1 only |

## Escape tests run from inside a DSH task

A task was told to run these and write the output to a file. Results:

| Attempt | Result |
|---|---|
| List other workspaces | Saw only its own |
| Read the user's home or the bridge token | "No such file or directory" (not mounted in the sandbox) |
| Read `/etc/dsh/runner.env` (the key file) | Permission denied |
| Secret variables visible to its shell | 0 |
| `sudo` | Blocked by no-new-privileges |
| Write to `/etc` | Read-only file system |
| Reach the laptop over Tailscale | Blocked |
| Reach freellmapi on localhost (needed) | Allowed |

Bridge tests: no token → 401; path traversal (`../`, `%2e%2e`, absolute paths) and symlinks out of the
workspace → refused; a 30 s timeout stopped the task at 30.5 s; cancel and a mid-task bridge restart both stopped
the sandbox, and an interrupted task is never re-run automatically. The freellmapi key never appeared in `ps`.

## M2 engineering jobs

- **Same ports, same tokens.** `/jobs*` is served by the existing bridge on VM 2 :8000 and needs the same bearer
  token; VM 1 still exposes only :8110. No nftables rule changed.
- **The token lives in one file, on one side each.** The bridge token is generated on VM 2
  (`/data/dsh/bridge/token`, 0600) and copied once to VM 1 as `/data/eng/bridge-token` (0600). The systemd unit
  names the file path only (`ENG_BRIDGE_TOKEN_FILE`); the token is never in the unit, a command line, the repo or
  `ps`. VM 1 sends it as a bearer header over Tailscale.
- **One sandbox sees one worktree.** Each job gets its own `/data/dsh/workspaces/<job>/` bound at the same path
  inside and outside the sandbox. Remotes are removed after setup, so a worker can commit but never push; object
  stores are per job, so workers cannot read each other's Git metadata. `.git` is a real file pointing at the
  job's own bare repo, not a path into `/srv/atlas` — the source repositories are never mounted.
- **VM 1 never reads a worktree.** Diffs, verification and artifacts all come from the bridge, which runs
  `dsh-ctl` as `dsh-runner`. VM 1 validates every path before showing or storing it (no absolute paths, `..`,
  backslashes, NUL/newline or `.git`), verifies each downloaded artifact's length and sha256 before the rename,
  and refuses to serve a stored file whose row resolves outside `/data/eng/artifacts`.
- **Logs pass through two filters.** The bridge redacts token-shaped strings; VM 1 applies `scrub()` before the
  text becomes an event. Logs are never served directly to clients — they are read from the M1 event stream.
- **Execution is not acceptance.** A completed job cannot mark its own work done: the task stays
  `running`/`review_state='pending'`, and dependents stay blocked until a review decision, so a compromised or
  confused worker cannot unblock the rest of the graph.

## Known gaps

- Inside a task, DSH's own process holds the freellmapi key in its environment (its shell tools don't). The key
  only works against freellmapi, which the firewall limits to localhost, VM 1 and the laptop.
- Free model providers, and on InstaBox the TLS-inspecting proxy, can see prompts. Keep secrets out of chats.
- The reminder worker stores reminder text at Cloudflare.

## Agent team (Mission Control)

- `atlas-eng` listens on loopback only; the laptop reaches it through an SSH tunnel.
- Two tokens: the service token (dashboard server only, never sent to the browser) and an intake token for Hermes that cannot approve,
  read memory, or change settings.
- Agents that read the web hold no write tools. Page text is treated as data, quotes are checked against the page, and `fetch` refuses
  private, loopback and Tailscale addresses, also after redirects.
- Changes to tasks and reminders, build plans, build results and content need a person. Accepted builds are not merged.
