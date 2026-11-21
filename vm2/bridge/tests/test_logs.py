"""Offset reads of job logs: binary safety, separate streams, monotonic offsets, resync, bounds, redaction.
All secret-looking values in this file are synthetic."""
import base64

import pytest

import logs

JOB = "eng-0123456789abcdef"


@pytest.fixture
def root(tmp_path):
    (tmp_path / "jobs" / JOB).mkdir(parents=True)
    return tmp_path


def put(root, stream, data: bytes):
    (root / "jobs" / JOB / f"{stream}.log").write_bytes(data)


def text(chunk) -> bytes:
    return base64.b64decode(chunk["data_b64"])


def test_empty_and_missing_files(root):
    put(root, "stdout", b"")
    c = logs.read_stream(root, JOB, "stdout")
    assert c == {"stream": "stdout", "data_b64": "", "size": 0, "next": 0, "eof": True, "resync": False}
    m = logs.read_stream(root, JOB, "stderr")                       # never created
    assert m["size"] == 0 and m["eof"] is True and text(m) == b""


def test_streams_are_distinct_and_binary_safe(root):
    put(root, "stdout", b"plain out\n")
    put(root, "stderr", b"caf\xc3\xa9 \xff\xfe bad bytes\n")
    out, err = logs.read_stream(root, JOB, "stdout"), logs.read_stream(root, JOB, "stderr")
    assert text(out) == b"plain out\n" and text(err) == b"caf\xc3\xa9 \xff\xfe bad bytes\n"
    assert out["stream"] == "stdout" and err["stream"] == "stderr"


def test_offsets_are_monotonic_and_reassemble_the_file(root):
    lines = [f"line {i} " + "x" * (i % 37) + "\n" for i in range(4000)]
    data = "".join(lines).encode()
    put(root, "stdout", data)
    off, got, seen = 0, b"", []
    while True:
        c = logs.read_stream(root, JOB, "stdout", off, limit=1000)
        assert c["next"] >= off and (c["next"] > off or c["eof"])
        seen.append(c["next"])
        got += text(c)
        off = c["next"]
        if c["eof"]:
            break
    assert got == data and seen == sorted(seen) and len(seen) > 10


def test_chunks_are_line_aligned_while_more_data_follows(root):
    put(root, "stdout", b"aaaa\nbbbb\ncccc\ndddd\n")
    c = logs.read_stream(root, JOB, "stdout", 0, limit=12)
    assert text(c) == b"aaaa\nbbbb\n" and c["next"] == 10 and not c["eof"]
    put(root, "stdout", b"one very long line without any newline at all")
    c = logs.read_stream(root, JOB, "stdout", 0, limit=10)
    assert len(text(c)) == 10 and c["next"] == 10          # no newline to cut at: progress is still made


def test_offset_beyond_size_resyncs_from_zero(root):
    put(root, "stdout", b"short\n")
    c = logs.read_stream(root, JOB, "stdout", 9999)
    assert c["resync"] is True and text(c) == b"short\n" and c["next"] == 6


def test_chunk_limit_is_capped_at_64_kib(root):
    put(root, "stdout", b"y" * 200_000)
    c = logs.read_stream(root, JOB, "stdout", 0, limit=10**9)
    assert len(text(c)) == 65536 and not c["eof"]


@pytest.mark.parametrize("secret,tag,leak", [
    (b"Authorization: Bearer abcdefghijklmnop1234", b"Bearer [redacted]", b"abcdefghijklmnop1234"),
    (b"key sk-abcdefghijklmnopqrstu done", b"sk-[redacted]", b"abcdefghijklmnopqrstu"),
    (b"ssh ibssh_FAKE0LOGIN0FOR0TESTS@example.invalid", b"ibssh_[redacted]", b"FAKE0LOGIN0FOR0TESTS"),
    (b"export API_KEY=supersecretvalue99", b"API_KEY=[redacted]", b"supersecretvalue99"),
])
def test_secrets_are_redacted(root, secret, tag, leak):
    put(root, "stdout", b"before\n" + secret + b"\nafter\n")
    out = text(logs.read_stream(root, JOB, "stdout"))
    assert tag in out and leak not in out and b"before" in out and b"after" in out


def test_a_secret_is_never_split_across_chunks(root):
    put(root, "stdout", b"x" * 20 + b"\nKEY=ibssh_abcdefghijklmnopqrstuvwxyz\n" + b"z" * 20 + b"\n")
    off, got = 0, b""
    while True:
        c = logs.read_stream(root, JOB, "stdout", off, limit=30)
        got += text(c)
        off = c["next"]
        if c["eof"]:
            break
    assert b"abcdefghij" not in got and b"ibssh_[redacted]" in got


def test_invalid_job_or_stream_is_rejected(root):
    for job, stream in (("../etc", "stdout"), (JOB, "stdin"), ("task-000000000000", "stdout")):
        with pytest.raises(ValueError):
            logs.read_stream(root, job, stream)
