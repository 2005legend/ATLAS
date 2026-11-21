# M2 cross-component tests

The unit tests on each side of the engineering bridge use stubs, so they cannot see a disagreement between the
two sides. The runners here exercise the real code on both sides together.

## `run_contract.py` (available)

Runs the **VM 1 code** (`assistant/eng_service`: `BridgeClient`, `Poller`, `executions`) against the **real VM 2
bridge app** (`vm2/bridge`). The bridge's `dsh-ctl` is scripted, so there is no sudo, no systemd and no real job;
nothing on a real VM is touched. It listens on a random loopback port and cleans up its temp folders.

```bash
pip install fastapi uvicorn httpx pytest
python tests/m2/run_contract.py            # exit 0 only if every check passes
```

| Group | What it proves |
|---|---|
| A | The client's job spec is accepted by the real bridge; status fields match what the client reads; stdout and stderr stream as separate streams; a secret in the output is redacted; stored offsets equal the bytes read; exit 0 leaves the task `running` with `review_state='pending'` (not `done`); the artifacts endpoint is understood. |
| B | A job that finishes with 200 KB of unread output delivers **every byte** to VM 1 before its execution is closed. |
| C | A wrong bridge token is treated as an outage (the work stays queued/running), not as a failed job. |
| D | A bridge that accepts connections but never answers does not stall startup reconciliation. |

History: the first version of this run found three real defects in the VM 1 code (lost output tail, a bad token
failing the work, a startup stall); they are fixed and covered by `assistant/eng_service/test_m2_hardening_*.py`.

## Not yet written (plan Task 16)

- `run_e2e.py`: real DSH on both VMs (two concurrent workers, cancel, timeout, restart mid-job, workspace recovery,
  exactly two concurrent units).
- `run_security.py`: cross-worker isolation, traversal and symlink attempts, unauthenticated access, sandbox
  properties and firewall rules unchanged.

Both need the M2 bridge deployed on VM 2 (procedure: `docs/superpowers/plans/2026-11-21-atlas-m2-deploy-runbook.md`),
so they run only after that deploy is approved.
