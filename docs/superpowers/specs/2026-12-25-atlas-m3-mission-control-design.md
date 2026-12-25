# ATLAS M3: Mission Control (agent team, research workflow, dashboard)

Branch `eng/m3-mission`, on top of `eng/m2`. Built and tested locally; deployment is a separate, approved step
(`docs/11-mission-control.md`).

## 1. What exists (checked 2026-12-25, read-only)

| Piece | Where | Real state |
|---|---|---|
| Hermes gateway + Telegram bot | VM 1 | running |
| Assistant service `pa` (tasks, reminders, habits, briefing) | VM 1 :8100 | running, 12 open tasks |
| Cloudflare reminder worker (sends reminders/briefing, wakes the VMs) | Cloudflare | in use, not touched |
| `atlas-eng` (sessions, task graph, approvals, events) | VM 1 127.0.0.1:8110 | running the **M1** code, no bridge settings, empty |
| DSH bridge with `/jobs` (worktrees, 2 slots, logs, diffs) | VM 2 :8000 | **M2 live** since 2026-11-21, idle |
| freellmapi model gateway | VM 2 :3001 | running; `auto` works, `auto:chat` returned 502 when tested |
| VM 1 to VM 2 `/jobs` link (M2 "Gate 2") | - | **not deployed**; needs the bridge token copied by the owner |
| Agent roles, research workflow, multi-agent dashboard | - | did not exist |

Both VMs idle-pause. Nothing on them runs while paused except the Cloudflare worker's reminders.

## 2. Decisions and trade-offs

1. **Extend `atlas-eng`; no new service.** M1 already has the durable task graph, approvals and append-only events, and
   M2 has the DSH execution path. Mission adds sidecar tables (`mc_*`) and a `/mission` router. Alternatives: Hermes'
   built-in kanban (its schema is not ours and changes on update), or a new service (a second task store to reconcile).
2. **Off by default.** `MISSION_ENABLED=1` starts the crew. Without it the service behaves exactly as M2.
3. **Telegram is untouched.** Hermes stays the only thing talking to Telegram. It gains one small MCP server with an
   *intake-only* token: it can start, read, pause and cancel goals, but can never approve anything.
4. **Bounded workflows, not free-running agents.** Each role is a short, budgeted program around model calls. Free
   models are too unreliable for open-ended loops, and bounded steps can be replayed and tested. Cost: agents cannot
   invent a new workflow. Change this if a stronger model becomes the default.
5. **Research sources are key-free public APIs** (Europe PMC, DOAJ, arXiv, OpenAlex, Hacker News, GitHub; Wikipedia only with `MISSION_CONTACT` set, as its robot policy requires) plus an optional
   SearXNG URL. **Limit: without SearXNG there is no general web search**, so shopping, local or news questions are
   weak. Alternatives: SearXNG container on VM 1 (free, needs an install) or a paid search API.
6. **Paid fallback model stays off.** It needs `MISSION_PAID_DAILY_CAP` above 0. Free-tier limits decide throughput.
7. **Laptop access through an SSH tunnel**, so port 8110 stays loopback-only and no firewall rule changes.

## 3. Team

| Agent | Role | VM | Model tier | Tools | Writes | Schedule |
|---|---|---|---|---|---|---|
| Atlas | Chief of staff: intake, breakdown, handoffs, final report | 1 | smart | none | tasks, notifications | always on |
| Compass | Planner: day plans, build plans | 1 | smart | `pa_read` | proposals for approval | optional daily |
| Scout | Researcher (up to 3 in parallel) | 1 | fast | `search`, `fetch` | findings | optional daily |
| Sage | Analyst: compares findings, finds disagreements | 1 | smart | none | comparison | on demand |
| Quill | Writer: reports, content drafts | 1 | smart | none | artifacts (draft) | on demand |
| Forge | Builder | 2 | DSH | `dsh` | its own worktree branch | on demand |
| Argus | Reviewer | 1 | smart | `diff_read` | verdicts | on demand |
| Pulse | Operations | 1 | none | `health` | health records | every 30 min |

The machine-readable version (inputs, outputs, memory, permissions) is `mission/team.py`; the Team page renders it.
A tool call outside an agent's list, or outside its task's brief, is refused in code.

## 4. Life of a goal

```
Telegram -> Hermes -> mission_start (MCP) \
Dashboard "New goal" ----------------------> POST /mission/goals  (deduplicated)
Schedule ---------------------------------/        |
                                          Atlas: intake (kind, title, breakdown)
  research  Scout x N -> Sage compare -> Quill write -> Argus review -> [Quill revise -> Argus] -> done
  content   same, then a HUMAN approval before it counts as approved
  build     Compass plan -> HUMAN -> Forge (VM 1 executions -> bridge /jobs -> DSH on VM 2) -> Argus reads diff -> HUMAN
  day_plan  Compass reads tasks/habits -> plan -> HUMAN approves any task/reminder it wants to add
                                                   |
                                    result, sources, events -> dashboard; short message -> outbox -> Telegram
```

- **Queue:** the M1 `tasks` table. The claim is one compare-and-set with a lease and a token; every write-back checks the
  token, so a worker that lost its lease cannot commit.
- **Task states (M1):** pending -> ready -> running -> done | failed | cancelled | interrupted.
- **Goal states:** queued -> running -> awaiting_approval -> done | failed | cancelled, plus a `paused` flag.
- **Handoffs:** `mc_handoffs`: from, to, kind, payload validated against a schema, sha256, run id. An invalid handoff is
  stored as `rejected` with the reason and never reaches the next agent. Agents see handoffs, not each other's transcripts.
- **Brief on every task:** objective, expected output, tools, source limits, budget, stopping conditions.

## 5. Failure handling

| Failure | Behaviour |
|---|---|
| Model gateway, bridge or VM 2 unreachable | task goes back to ready with backoff (30 s up to 15 min), **no attempt used**; fails after 24 h |
| Bad model output | one repair request, then a normal retry; 3 attempts |
| One of several investigations fails | the rest continue and the report must list the gap; all failing fails the goal |
| Service restart | read-only agent work is re-queued; DSH jobs are reconciled with the bridge (M2), never resubmitted |
| Crash while applying an approved action | action is marked `unknown` and needs a human; it is never repeated automatically |
| Cancel | running work stops at its next checkpoint; the DSH job is cancelled on the bridge |
| Duplicate goal | same text while active, or within 10 minutes, returns the existing goal |

## 6. Security

- Fetched text is untrusted: agents that read the web hold no write tools, their output must fit a schema, and quotes are
  checked against the page text. Text that looks like instructions is flagged on the source.
- `fetch` allows http(s) to public addresses only, re-checked and pinned per redirect, with size and type limits. It
  cannot reach the tailnet or loopback.
- Tokens are read from files, never logged; known secret values are removed from anything stored.
- Nothing merges, posts, or edits the running system. "Improvements" are proposals that need a human, and then become
  ordinary build goals with their own approvals.

## 7. Phases

| Phase | Content | State |
|---|---|---|
| A | backend, research/content/day-plan/build workflows, dashboard, tests, all local | this branch |
| B | VM 1 deploy with the crew on, dashboard through the tunnel | needs approval |
| C | bridge token + `ENG_BRIDGE_URL` (M2 Gate 2), real DSH build goals | needs owner to copy the token |
| D | Hermes MCP tool and Telegram result messages | needs approval |
| E | general web search (SearXNG); waking VM 1 for scheduled agents | needs a decision |
