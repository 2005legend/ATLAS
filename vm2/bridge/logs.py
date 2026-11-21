"""Offset-based reads of a job's durable stdout/stderr files (written by systemd, owned by dsh-bridge 0640).

Chunks are returned base64-encoded so non-UTF-8 output survives, line-aligned where possible so a secret on one
line can never be split across two chunks, and best-effort redacted (Bearer tokens, sk- keys, ibssh_ logins).
`next` is always a byte offset into the real file; the redacted text may be shorter or longer than the raw bytes.
"""
from __future__ import annotations

import base64
import os
import re
from pathlib import Path

JOB_RE = re.compile(r"^eng-[0-9a-f]{12,64}$")
STREAMS = ("stdout", "stderr")
MAX_CHUNK = 65536
_REDACT = [
    (re.compile(rb"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{8,}"), b"Bearer [redacted]"),
    (re.compile(rb"\bsk-[A-Za-z0-9_\-]{12,}"), b"sk-[redacted]"),
    (re.compile(rb"\bibssh_[A-Za-z0-9]+"), b"ibssh_[redacted]"),
    (re.compile(rb"(?i)\b(api[_-]?key|token|secret|password)(\s*[=:]\s*)[^\s\"']{6,}"), rb"\1\2[redacted]"),
]


def redact(data: bytes) -> bytes:
    """Log output: every pattern, including `key=value` assignments."""
    for pat, repl in _REDACT:
        data = pat.sub(repl, data)
    return data


def redact_basic(data: bytes) -> bytes:
    """Source files and diffs: only token-shaped secrets (Bearer, sk-, ibssh_). Code such as `token = x` stays readable."""
    for pat, repl in _REDACT[:3]:
        data = pat.sub(repl, data)
    return data


def _pread(fd: int, size: int, offset: int) -> bytes:
    if hasattr(os, "pread"):
        return os.pread(fd, size, offset)
    os.lseek(fd, offset, os.SEEK_SET)  # laptop fallback (Windows): same behaviour, not thread-safe
    return os.read(fd, size)


def read_stream(root: Path, job: str, stream: str, offset: int = 0, limit: int = MAX_CHUNK) -> dict:
    if not JOB_RE.match(job) or stream not in STREAMS:
        raise ValueError("invalid job or stream")
    limit = max(1, min(int(limit), MAX_CHUNK))
    path = Path(root) / "jobs" / job / f"{stream}.log"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return {"stream": stream, "data_b64": "", "size": 0, "next": 0, "eof": True, "resync": offset > 0}
    try:
        size = os.fstat(fd).st_size
        resync = offset > size or offset < 0
        start = 0 if resync else offset
        raw = _pread(fd, limit, start)
    finally:
        os.close(fd)
    end = start + len(raw)
    if end < size and b"\n" in raw:  # more data follows: cut at the last newline so lines are never split
        cut = raw.rfind(b"\n") + 1
        raw, end = raw[:cut], start + cut
    return {"stream": stream, "data_b64": base64.b64encode(redact(raw)).decode(), "size": size, "next": end,
            "eof": end >= size, "resync": resync}
