# 4. VM 2: models, freellmapi, the DSH sandbox and the bridge

All commands run on VM 2 unless marked otherwise. Replace the placeholders in the `vm2/` files first.

## Firewall first

`vm2/nftables.conf` lets only VM 1 (and the VM itself) reach Ollama (11434) and the bridge (8000), lets only VM 1
and your laptop reach freellmapi (3001, a Docker port, so it needs the `forward` chain), and blocks the sandbox
user `dsh-runner` from opening connections to any Tailscale address.

```bash
sudo cp nftables.conf /etc/nftables.conf     # after replacing VM1_TAILSCALE_IP / LAPTOP_TAILSCALE_IP
sudo nft -c -f /etc/nftables.conf && sudo nft -f /etc/nftables.conf && sudo systemctl enable nftables
```

## Ollama (offline fallback model)

```bash
sudo apt-get update && sudo apt-get install -y zstd     # the Ollama installer needs it
curl -fsSL https://ollama.com/install.sh | sh
sudo mkdir -p /data/ollama/models && sudo chown -R ollama:ollama /data/ollama
sudo mkdir -p /etc/systemd/system/ollama.service.d && sudo cp ollama-override.conf /etc/systemd/system/ollama.service.d/override.conf
sudo systemctl daemon-reload && sudo systemctl restart ollama
ollama pull qwen3.5:4b
printf 'FROM qwen3.5:4b\nPARAMETER num_ctx 65536\n' > /tmp/m && ollama create qwen3.5-4b-64k -f /tmp/m
```

A 4B model on 4 vCPU writes about 2.5 tokens/s. That's too slow for coding tasks (it timed out on 2 of 3) but
fine as a last-resort fallback when every free provider is down.

## freellmapi (the free-model router)

```bash
sudo mkdir -p /data/freellmapi && sudo chown "$USER" /data/freellmapi && cd /data/freellmapi
git clone https://github.com/tashfeenahmed/freellmapi src && cd src
git checkout <latest release tag>                 # pin a version; this build used v0.16.20
(umask 077; printf 'ENCRYPTION_KEY=%s\nPORT=3001\n' "$(openssl rand -hex 32)" > .env)
cp ../../path/to/freellmapi-compose.override.yml compose.override.yml   # edit VM2_TAILSCALE_IP
```

Two VM-specific fixes, both needed in this build:

- **Docker DNS.** After Tailscale is up, the VM's DNS points at `100.100.100.100`, which containers can't reach,
  so builds fail with "Temporary failure resolving". Give Docker the original resolvers and make it start after
  Tailscale (freellmapi publishes on the Tailscale IP):

  ```bash
  sudo cp docker-daemon.json /etc/docker/daemon.json
  sudo mkdir -p /etc/systemd/system/docker.service.d && sudo cp docker-wait-tailscale.conf /etc/systemd/system/docker.service.d/
  sudo systemctl daemon-reload && sudo systemctl restart docker
  ```

- **TLS-inspecting proxy.** InstaBox routes HTTPS through its own proxy, so containers must trust its CA. The
  override file mounts `/usr/local/share/ca-certificates/instabox-proxy.crt` and sets `NODE_EXTRA_CA_CERTS`.
  On another host, delete those two lines.

Build from source (not the `curl | bash` installer) and start it:

```bash
sudo docker compose build && sudo docker compose up -d
sudo docker compose logs | grep 'setup code'
```

Open `http://VM2_TAILSCALE_IP:3001` from your laptop, create the admin account with the setup code, add one API
key per provider (one account per provider; several accounts to stretch free limits breaks most providers'
terms), and create a unified API key (`freellmapi-…`).

**Check:** `curl -s http://127.0.0.1:3001/api/ping` returns `{"status":"ok"…}`.

## DeepSeek Harness in a per-task sandbox

```bash
sudo npm install -g @deepseek-ai/dsh@latest            # needs Node 22+
sudo useradd --system --home-dir /data/dsh/home --shell /usr/sbin/nologin dsh-runner
sudo useradd --system --home-dir /data/dsh/bridge --shell /usr/sbin/nologin dsh-bridge
sudo mkdir -p /data/dsh/{workspaces,homes,inbox,results,logs,bridge} /etc/dsh
sudo chown root:root /data/dsh/workspaces /data/dsh/homes && sudo chmod 0711 /data/dsh/workspaces /data/dsh/homes
sudo chown -R dsh-bridge:dsh-bridge /data/dsh/{inbox,results,logs,bridge} && sudo chmod 0700 /data/dsh/{inbox,results,logs,bridge}
sudo install -m 0644 cordis.patch.yml /etc/dsh/cordis.patch.yml
sudo install -m 0600 runner.env.example /etc/dsh/runner.env      # then put your freellmapi key in it
sudo install -m 0755 dsh-ctl /usr/local/sbin/dsh-ctl
echo 'dsh-bridge ALL=(root) NOPASSWD: /usr/local/sbin/dsh-ctl' | sudo tee /etc/sudoers.d/dsh-bridge && sudo chmod 0440 /etc/sudoers.d/dsh-bridge
sudo visudo -cf /etc/sudoers.d/dsh-bridge
```

`dsh-ctl` is the only thing the bridge may run as root. Each task runs as a transient systemd unit:
`User=dsh-runner`, `TemporaryFileSystem=/data` with only that task's workspace and home bound back,
`ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `NoNewPrivileges`, 2 GB memory, 3 CPUs and a hard time
limit. The freellmapi key comes from the root-only `EnvironmentFile`, never a command line.

## The delegation bridge

```bash
sudo -u dsh-bridge sh -c 'cd /data/dsh/bridge && uv venv -q .venv && uv pip install -q --python .venv/bin/python fastapi "uvicorn[standard]"'
sudo install -o dsh-bridge -m 0644 bridge/app.py /data/dsh/bridge/app.py
sudo -u dsh-bridge sh -c 'umask 077; python3 -c "import secrets;print(secrets.token_urlsafe(32))" > /data/dsh/bridge/token'
sudo cp dsh-bridge.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now dsh-bridge
```

**Check:** `curl -s localhost:8000/health` shows `"bridge":"ok"`, `"freellmapi":"ok"` and `"dsh":true`.

## M2 engineering jobs (same bridge, port 8000)

M2 gives an engineering task a real Git worktree on VM 2 and streams its logs, diffs and artifacts back to VM 1.
No port is added: the job endpoints live on the existing bridge (`/jobs*`), VM 1 still listens only on
`127.0.0.1:8110`, and the firewall is unchanged.

**Workspace, per job.** `/data/dsh/workspaces/<job>/` contains a private shallow **bare** repository (`repo.git`)
cloned from an allowlisted source in `/etc/dsh/bridge/repos.json` (this build: `atlas` →
`/srv/atlas/repos/atlas.git`), plus a genuine linked worktree (`tree/`) on branch
`eng/s<session>-t<task>-a<attempt>`. The job directory is the only `/data` path bound into its sandbox, at the
same path inside and outside, so `.git` and `git status` work in the sandbox. Remotes are removed after setup
(nothing can be pushed), each job has its own object store, and one worker cannot read another's Git metadata.
`dsh-runner` owns the worktree; `dsh-bridge` owns `workspace.json` and the job row.

**Shared slots.** `MAX_SLOTS = 2`: at most two engineering sandboxes run at once across all sessions. A third
job stays `queued` in the bridge; there are no per-session reservations. `/health` reports `slots`,
`running_by_kind`, `queued_by_kind` and `zombie_units`.

**Execution is not acceptance.** A job that exits 0 is `completed`, which means DSH ran and committed — not that
the work is accepted. On VM 1 the task stays `running` with `review_state='pending'` and no lease until a review
accepts it; only then do dependent tasks unblock. A `failed`, `timed_out` or `cancelled` job fails or cancels the
task and cascades to dependents; `interrupted` and `lost` leave dependents blocked.

**Endpoints** (bearer auth; reachable from VM 1 only):

| Endpoint | Purpose |
|---|---|
| `POST /jobs` | 201 for a new job, 200 for a duplicate `(task_id, attempt)`. `repo_key` must be allowlisted (`atlas`), `input_files` must be empty, `timeout_s` 30–7200 |
| `GET /jobs/{id}` | status, state, exit code, error |
| `POST /jobs/{id}/cancel` | stop the sandbox; terminal once cancelled |
| `GET /jobs/{id}/logs?stdout_after=N&stderr_after=M` | new chunks with offsets and a `resync` flag when the bridge had to restart |
| `GET /jobs/{id}/diff?include_untracked=0\|1` | structured Git view from `dsh-ctl diff-json`; `409 index_locked` / `409 workspace_unavailable` are transient |
| `GET /jobs/{id}/verify` | committed SHA and worktree checks |
| `GET /jobs/{id}/artifacts` | only `patch`, `untracked`, `manifest` |
| `GET /jobs/{id}/artifacts/{kind}` | one file, ≤200 MB, with `X-Content-SHA256` |

**Install M2 on VM 2 (first part of the deployment):**

```bash
sudo systemctl stop dsh-bridge
sudo install -o dsh-bridge -m 0644 bridge/*.py /data/dsh/bridge/
sudo install -o root -m 0755 dsh-ctl /usr/local/sbin/dsh-ctl
sudo install -o root -m 0600 bridge/repos.json /etc/dsh/bridge/repos.json   # edit the source paths
sudo -u dsh-bridge sh -c 'cd /data/dsh/bridge && umask 077 && python3 migrate_m2.py \
  --db /data/dsh/bridge/tasks.db --backup-dir /data/backups --apply'
sudo systemctl restart dsh-bridge
```

The migration is additive (new columns/tables only), so the previous bridge code still runs against it. The bridge
must be stopped for `--apply`; the script takes its own copy first. Confirm `PRAGMA integrity_check` and
`PRAGMA foreign_key_check` afterwards, then verify `/health` plus the legacy `/tasks` smoke before any M2 job
starts.

**Recovery.** Reconciliation never resubmits: on restart VM 1 asks the bridge about each in-flight job, reattaches
confirmed-running ones, marks a job the bridge no longer knows as `lost`, and leaves an unreachable bridge's jobs
exactly as they were. `sudo dsh-ctl workspace-recover <job>` rebuilds `repo.git` + `tree/` from
`snapshots/<job>/` when a worktree is damaged; claim-based tasks that were in flight are marked interrupted and
never re-run automatically.

**Limits.** Two concurrent jobs, 30–7200 s per job, logs streamed in bounded chunks, artifacts 200 MB per file
and 500 MB per execution on VM 1. Diffs are read-only and computed by the bridge, never merged on VM 1.

## Connect Hermes (on VM 1)

```bash
mkdir -p /data/hermes/mcp && cd /data/hermes/mcp
uv venv -q .venv && uv pip install -q --python .venv/bin/python 'mcp>=1.2,<2'    # mcp 2.x renamed FastMCP
cp dsh_mcp.py /data/hermes/mcp/
ssh VM2 'sudo cat /data/dsh/bridge/token' > /data/hermes/mcp/dsh_token && chmod 600 /data/hermes/mcp/dsh_token
hermes config set mcp_servers.dsh.command /data/hermes/mcp/.venv/bin/python
hermes config set mcp_servers.dsh.args '["/data/hermes/mcp/dsh_mcp.py"]'
hermes config set mcp_servers.dsh.env.DSH_BRIDGE_URL http://VM2_TAILSCALE_IP:8000
```

Then make freellmapi Hermes's main model. Save the unified key on VM 1 first:
`read -rp 'freellmapi key: ' K && printf 'FREELLMAPI_API_KEY=%s\n' "$K" >> /data/hermes/.env && unset K`.

### A chat-only model list (`auto:chat`)

Don't point Hermes at `auto:smart`. Every Hermes turn sends about 22K tokens (instructions plus ~50 tool
definitions), and free tiers limit tokens per minute: Groq's gpt-oss-120b allows 8K, so it can never take a chat
turn. With `auto:smart` the router ends up on whatever fits, which in this build was a coding model a third of the
time and 3B–8B models a quarter of the time. In basic conversation that reads as "the bot is dumb".

In the freellmapi dashboard, add a free Google AI Studio key (no card), then create a named chain `chat` on the
Fallback page, starting empty, with only models that accept a 22K prompt and talk well, best first:

1. Gemini Flash models (each has its own ~20 requests/day, so several of them add up). Skip any that answer
   Hermes with `400 invalid argument`.
2. A strong OpenRouter free model if you have one (e.g. a frontier preview with 50 requests/day).
3. Mistral as overflow: ministral-14b, then mistral-code. Leave out the 3B/8B models.

Keep the routing strategy on `balanced`, so models that keep failing (Google's free tier often answers `503 high
demand`) are demoted.

```bash
hermes config set model.base_url http://VM2_TAILSCALE_IP:3001/v1
hermes config set model.default auto:chat
hermes config unset model.api_key
hermes config set model.key_env FREELLMAPI_API_KEY
hermes config set agent.api_max_retries 1     # freellmapi already fails over across the chain
hermes config set fallback_providers '[]'      # fail fast; see below
systemctl --user restart HERMES_GATEWAY_UNIT
```

**Fail fast or fall back?** When every model in the chain is rate-limited, Hermes can either answer at once with
"Limit resets at HH:MM" (above), or fall back to a local 4B model. In this build the local fallback plus Hermes's
default 3 retries (30 s, then 60 s) made a busy moment take 2–3 minutes for a weak answer, so it was switched off.
To use the local models instead:

```bash
hermes config set agent.api_max_retries 3
hermes config set fallback_providers '[{"provider":"custom","model":"qwen3.5-4b-64k","base_url":"http://LAPTOP_TAILSCALE_IP:11434/v1","api_key":"ollama"},{"provider":"custom","model":"qwen3.5-4b-64k","base_url":"http://VM2_TAILSCALE_IP:11434/v1","api_key":"ollama"}]'
```

Measured with 20 chat messages: answers clearly better than before (warm, specific, naming real tasks), median
about 30 s because of Google's 503s; roughly 35–40 good replies a day fit in the free Gemini quota.

**Check:** `hermes mcp test dsh` finds 8 tools. In Telegram: "Use DSH to write a prime checker with pytest tests
and run them." It reports a task id and the test output within a minute or so.

## Coding routes: free models, best first

Jobs from Mission Control run `/usr/local/lib/atlas/coder` (`vm2/coder`) inside the usual sandbox. It tries the lines of
`/etc/dsh/coding-routes` (`vm2/coding-routes.example`) in order:

1. **OpenCode** with its free models: DeepSeek V4.1 Flash, Big Pickle, GLM 5.3 Flash. OpenCode's terms allow these only inside OpenCode, so they
   are not in freellmapi. All share one small free allowance (one or two jobs when tested). Big Pickle may use what it sees for training.
2. **DeepSeek harness (DSH)** on freellmapi's `auto:coding` chain: Codestral, Mistral Code, Ministral 14B, Gemini Flash-Lite.

A job is done only with a commit and a passing `VERIFY:` command from the approved plan. The launcher skips OpenCode when its allowance is used up,
waits out per-minute limits, stops silent models, and gives an unfinished try one more go. Test tools are in `/opt/atlas-dev` (FastAPI, pytest, ...).

Contest of 2026-12-25, hidden tests on two real tasks: DeepSeek V4.1 Flash 14/14 (second task cut off by the allowance); DSH chain 10/14 and 7/7;
Big Pickle did not finish before the allowance ran out. So: read the backup's work closely when a task has tricky edge cases.

Coding jobs start from VM 2's private repo copy. After committing on the laptop, refresh it with `laptop\sync-vm2-repo.ps1`.
The same command puts a read-only snapshot on VM 1 (`/data/eng/code`), which Compass reads when it plans a build.
Tests: `bash vm2/tests/coder_test.sh` (no root), `sudo bash vm2/tests/vm2_job_test.sh vm2/dsh-ctl`.
