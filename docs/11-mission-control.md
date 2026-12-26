# 11. Mission Control: the agent team

Eight agents that take a goal, split it up, do the work on your two VMs, check each other, and ask you before anything
changes. Design and failure rules: `docs/superpowers/specs/2026-12-25-atlas-m3-mission-control-design.md`.

You can give it a goal from Telegram (through Hermes) or on the dashboard. Reminders, habits and the morning briefing are not
part of it and keep working when it is off.

## Try it on the laptop first (changes nothing on the VMs)

Needs Python with `fastapi uvicorn httpx`, Tailscale on, and VM 2 awake (it runs the models). Edit the lines at the top of
`laptop/mission.ps1`, then:

```powershell
.\laptop\mission.ps1 -Local
```

It uses sample tasks, not your real ones. Data stays in `%LOCALAPPDATA%\atlas-mission`.

## Put it on VM 1

Each numbered step can be checked before the next. **You** create or copy the secrets (step 3).

1. Back up: `~/bin/hermes-backup.sh`, then keep the running code: `cp -a /data/eng/service /data/eng/service.before-m3`.
2. Copy `assistant/eng_service/*.py`, `assistant/eng_service/mission/`, `requirements.txt` to `/data/eng/service/`,
   `assistant/atlas-eng.service` to `~/.config/systemd/user/`, `vm1/hermes-backup.sh` to `~/bin/`, `vm1/wake_vm2.py` to
   `/data/hermes/mcp/` (set the VM 2 address inside), and run `pip install -r requirements.txt` in the service's venv.
3. Secrets, all `chmod 600`:
   - `/data/eng/llm-key`: the model gateway's unified key (the one Hermes uses).
   - `/data/eng/intake-token`: a new random value, `python3 -c "import secrets;print(secrets.token_urlsafe(32))"`.
   - `/data/eng/mission.env`: from `assistant/mission.env.example`. Leave `MISSION_NOTIFY=off` and `ENG_BRIDGE_URL` out for now.
4. Migrate with the service stopped:
   ```bash
   cd /data/eng/service && systemctl --user stop atlas-eng
   .venv/bin/python migrate_m3.py --db /data/eng/eng.db --check
   .venv/bin/python migrate_m3.py --db /data/eng/eng.db --backup-dir /data/eng/backups --apply
   systemctl --user daemon-reload && systemctl --user start atlas-eng
   ```
5. Check: `curl -s 127.0.0.1:8110/health` answers, `journalctl --user -u atlas-eng -n 20` has no traceback, and
   `curl -s 127.0.0.1:8100/health` (the assistant) still answers.
6. On the laptop, save VM 1's `/data/eng/token` as `%USERPROFILE%\.hermes-dashboard\eng-token` and run `.\laptop\mission.ps1`.
   Give it a quick research goal and open Operations: gateway and assistant should be OK.

**Then, one at a time:**

- **Coding jobs on VM 2.** Copy VM 2's `/data/dsh/bridge/token` to VM 1's `/data/eng/bridge-token` (600), add
  `ENG_BRIDGE_URL=http://VM2_TAILSCALE_IP:8000` to `mission.env`, restart. Operations should show "reachable, token accepted".
- **Telegram.** Copy `assistant/mission_mcp/mission_mcp.py` to `/data/hermes/mcp/`, append the "agent team" section of
  `vm1/SOUL-additions.md` to `/data/hermes/SOUL.md`, then
  ```bash
  hermes config set mcp_servers.team.command /data/hermes/mcp/.venv/bin/python
  hermes config set mcp_servers.team.args '["/data/hermes/mcp/mission_mcp.py"]'
  hermes mcp test team        # three tools: team_start, team_status, team_control
  ```
  and restart the gateway.
- **Result messages.** `MISSION_NOTIFY=telegram` sends one line per finished, failed or waiting goal through the reminder service.

## Turn it off or roll back

- **Off:** `MISSION_ENABLED=0` in `mission.env`, restart. Goals stay stored; unfinished ones continue when it is on again.
- **Previous code:** stop the service, `mv service service.m3 && mv service.before-m3 service`, restore the old unit file, start.
  The extra tables are ignored by the old code (rehearsed on a copy of a database with 15 goals).
- **Database, only if it is damaged:** stop, move `eng.db*` aside, copy `/data/eng/backups/pre-m3-eng-*.db` to `eng.db`, start.
- **Telegram:** `hermes config unset mcp_servers.team`, remove the SOUL section, restart the gateway.

## Good to know

- VM 1 pauses when idle. A goal in progress continues when it wakes. Scheduled runs that were missed by over 3 hours are skipped.
- General web search uses the free public tiers of Parallel and Exa (no key; they see the search words). `MISSION_WEB=off` turns it off,
  `MISSION_SEARXNG_URL` puts your own SearXNG first.
- Free models have shared limits. Several goals at once will wait for each other; the board shows "waiting" with the reason.
- Costs: ₹0 unless `MISSION_PAID_DAILY_CAP` is above 0. That cap is checked before each call.
- "Accept" on a build does not merge anything. The branch stays in its VM 2 workspace.

## Tests

| Command | What it covers |
|---|---|
| `pytest assistant/eng_service` | everything with scripted models: flows, outages, restarts, limits, safety |
| `python tests/m2/run_contract.py` | VM 1 code against the real bridge app |
| `python tests/m3/run_cross_vm.py` | Telegram tool, both VMs' code, dashboard server; stops the bridge half-way |
| `python tests/m3/eval_live.py` | six everyday goals with real models and sources; scores results and steps |

When the live evaluation or daily use shows a fault in our code, add a scripted test for it. The first ones came from there:
long search queries that found nothing, a source that refused, uncited drafts, a sleeping gateway, and a review without the patch.

## On your phone (optional)

Install Tailscale on the phone, sign in with the laptop's account, then run `.\mission.ps1 -Phone` on the laptop and open the address it prints (the short name; Chrome
switches the full `.ts.net` name to https and fails with ERR_SSL_PROTOCOL_ERROR). It uses
`tailscale serve`, so it is reachable only inside your private network, never from the internet, and only while the laptop is on and that window is open.
The dashboard answers only devices that Tailscale lists as your own Android or iOS phones: VM 1 and VM 2 share your account, and code running there must not be
able to press Approve. Tests: `python -m pytest laptop/dashboard/test_server.py`.
