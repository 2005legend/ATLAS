# VM 1 fallback LLM (aicredits.in)

VM 2's freellm gateway is free but rate-limited (429s) and slow at times. VM 1
has a paid fallback endpoint for when freellm is unreachable or unreliable.

## Where the key lives

- `vm1/llm.env` — **gitignored** (`*.env` rule in `.gitignore`). Holds:
  - `ATLAS_FALLBACK_LLM_API_KEY` (sk-live-…, aicredits.in)
  - `ATLAS_FALLBACK_LLM_BASE_URL` (`https://aicredits.in/v1`)
  - `ATLAS_FALLBACK_LLM_MODEL` (`z-ai/glm-5.3-flash`, cheapest+fastest —
    alternates: `qwen/qwen3.8-27b`, `qwen/qwen3.5-27b`; avoid premium models
    like Gemini/Claude on this key)
- The key is never hardcoded in source or committed anywhere.

## Deploy to VM 1

```bash
scp vm1/llm.env vm1/llm_fallback.py vm1:/data/hermes/mcp/
ssh vm1 'chmod 600 /data/hermes/mcp/llm.env && chmod +x /data/hermes/mcp/llm_fallback.py'
ssh vm1 'python3 /data/hermes/mcp/llm_fallback.py --check'   # expect: fallback LLM ok
```

## Use

```bash
python3 /data/hermes/mcp/llm_fallback.py "Summarize today's reminders in one line"
cat note.txt | python3 /data/hermes/mcp/llm_fallback.py -
```

Exit code 0 prints the reply on stdout; failures (bad key, 5xx, offline) exit 1
with the reason on stderr — safe to wire into Hermes fallback hooks:

```bash
# pattern: freellm first, paid fallback only if freellm fails
python3 /data/hermes/mcp/wake_vm2.py \
  && curl -fsS http://$VM2_TS_IP:3001/v1/... \
  || python3 /data/hermes/mcp/llm_fallback.py "$PROMPT"
```

Rotating the key: edit `vm1/llm.env`, re-run `--check`. Never paste the key into
Slack/screenshots/commit messages.
