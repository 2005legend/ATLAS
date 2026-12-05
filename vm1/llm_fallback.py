#!/usr/bin/env python3
"""Fallback LLM client for VM 1 — used when the freellm gateway (VM 2) is unreliable.

Reads credentials from llm.env (this directory) or real environment variables.
The API key is NEVER hardcoded here and must never be committed.

Usage on VM 1:
    python3 /data/hermes/mcp/llm_fallback.py "Answer in one line: what is 2+2?"
    echo "..." | python3 /data/hermes/mcp/llm_fallback.py -
    python3 /data/hermes/mcp/llm_fallback.py --check        # smoke test only

Environment overrides (llm.env next to this script is loaded automatically):
    ATLAS_FALLBACK_LLM_API_KEY    (required)
    ATLAS_FALLBACK_LLM_BASE_URL   (default https://aicredits.in/v1)
    ATLAS_FALLBACK_LLM_MODEL      (default bytedance-seed/seed-2.0-lite)
    ATLAS_FALLBACK_LLM_TIMEOUT    (default 60)
Exit code 0 = got a reply (printed to stdout); 1 = failed (reason on stderr).
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent / "llm.env"
_BASE_URL_DEFAULT = "https://aicredits.in/v1"
_MODEL_DEFAULT = "bytedance-seed/seed-2.0-lite"


def _load_env_file() -> None:
    """Load the gitignored llm.env if it exists (no overwrites of real env)."""
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key and key not in os.environ:
            os.environ[key] = value


def _post(payload: dict) -> dict:
    """POST once and return parsed JSON (raises urllib errors as-is)."""
    api_key = os.environ["ATLAS_FALLBACK_LLM_API_KEY"]
    base_url = os.environ.get("ATLAS_FALLBACK_LLM_BASE_URL", _BASE_URL_DEFAULT)
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            # aicredits.in 403s the default Python-urllib UA
            "User-Agent": "atlas-vm1-fallback/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(
        req, timeout=float(os.environ.get("ATLAS_FALLBACK_LLM_TIMEOUT", "60"))
    ) as resp:
        return json.loads(resp.read().decode("utf-8"))


def chat(user_text: str, retries: int = 2) -> str:
    """Send a single user message; retries 429/timeout with short backoff."""
    model = os.environ.get("ATLAS_FALLBACK_LLM_MODEL", _MODEL_DEFAULT)
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": user_text}],
        "max_tokens": 800,
    }
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            data = _post(payload)
            return str(
                (data.get("choices") or [{}])[0]
                .get("message", {})
                .get("content", "")
                or ""
            ).strip()
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < retries:
                last_err = exc
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < retries:
                last_err = exc
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"fallback LLM failed after retries: {last_err}")


def main() -> int:
    _load_env_file()
    args = sys.argv[1:]
    if not args:
        print(__doc__, file=sys.stderr)
        return 1

    check_only = "--check" in args
    args = [a for a in args if a != "--check"]
    prompt = ""

    if args:
        prompt = args[0]
        if prompt == "-":
            prompt = sys.stdin.read()

    if not os.environ.get("ATLAS_FALLBACK_LLM_API_KEY"):
        print("ATLAS_FALLBACK_LLM_API_KEY is not set (missing llm.env?)", file=sys.stderr)
        return 1

    probe = prompt or "Reply with exactly: ok"
    try:
        reply = chat(probe)
    except Exception as exc:
        print(f"fallback LLM error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if not check_only:
        print(reply)
    else:
        print("fallback LLM ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
