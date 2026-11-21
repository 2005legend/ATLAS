"""Task 10: typed bridge client against a stdlib stub HTTP server."""
from __future__ import annotations

import hashlib
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import bridge_client

JOB = "eng-" + "a" * 16


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        call = {"method": self.command, "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body}
        self.server.calls.append(call)
        status, headers, payload = self.server.responder(self.server.calls, call)
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class Stub:
    def __init__(self, responder):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.calls = []
        self.server.responder = responder
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.02),
                                       daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def calls(self):
        return self.server.calls


def _json(status, payload, headers=None):
    return status, {"Content-Type": "application/json", **(headers or {})}, json.dumps(payload).encode()


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_job_id_and_idempotency_key_are_deterministic():
    expected = "eng-" + hashlib.sha256(b"42:1").hexdigest()[:16]
    assert bridge_client.job_id_for(42, 1) == expected
    assert bridge_client.job_id_for("42", 1) == expected
    assert bridge_client.job_id_for(42, 2) != expected
    assert bridge_client.idem_key(42, 1) == "eng:42:1"


def test_submit_sends_bearer_token_and_returns_view():
    seen = {}

    def responder(calls, call):
        seen["body"] = json.loads(call["body"])
        return _json(201, {"job_id": JOB, "state": "queued", "duplicate": False})

    spec = {"task_id": 1, "attempt": 1, "session_id": 2, "repo_key": "atlas", "base_branch": "main",
            "base_commit": None, "branch": "eng/1", "prompt": "do the work", "timeout_s": 60}
    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "tok-123", retries=1)
        view = client.submit(spec)
        call = stub.calls[0]
    assert view["job_id"] == JOB
    assert call["method"] == "POST" and call["path"] == "/jobs"
    assert call["headers"]["authorization"] == "Bearer tok-123"
    assert seen["body"]["repo_key"] == "atlas" and seen["body"]["task_id"] == 1


def test_submit_refuses_input_files_without_contacting_the_bridge():
    client = bridge_client.BridgeClient("http://127.0.0.1:9", "t", retries=1)
    with pytest.raises(ValueError):
        client.submit({"task_id": 1, "attempt": 1, "input_files": {"a": "b"}})


def test_five_xx_retries_then_succeeds():
    def responder(calls, call):
        if len(calls) < 3:
            return 503, {}, b"busy"
        return _json(200, {"job_id": JOB, "state": "running"})

    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "t", retries=3, backoff=0.001)
        assert client.status(JOB)["state"] == "running"
    assert len(stub.calls) == 3


def test_persistent_five_xx_raises_unavailable_after_retries():
    with Stub(lambda calls, call: (503, {}, b"down")) as stub:
        client = bridge_client.BridgeClient(stub.url, "t", retries=3, backoff=0.001)
        with pytest.raises(bridge_client.BridgeUnavailable):
            client.status(JOB)
    assert len(stub.calls) == 3


def test_connection_failure_raises_unavailable():
    client = bridge_client.BridgeClient(f"http://127.0.0.1:{_free_port()}", "t", retries=2,
                                        backoff=0.001, timeout=1)
    with pytest.raises(bridge_client.BridgeUnavailable):
        client.status(JOB)


def test_409_surfaces_as_bridge_conflict():
    with Stub(lambda calls, call: (409, {}, b'{"detail":"index_locked"}')) as stub:
        client = bridge_client.BridgeClient(stub.url, "t", retries=1)
        with pytest.raises(bridge_client.BridgeConflict) as info:
            client.diff(JOB)
    assert info.value.status == 409 and info.value.detail == "index_locked"


def test_404_surfaces_as_bridge_not_found():
    with Stub(lambda calls, call: (404, {}, b'{"detail":"job not found"}')) as stub:
        client = bridge_client.BridgeClient(stub.url, "t", retries=1)
        with pytest.raises(bridge_client.BridgeNotFound) as info:
            client.status(JOB)
    assert info.value.status == 404


def test_invalid_job_id_is_rejected_before_the_request():
    client = bridge_client.BridgeClient("http://127.0.0.1:9", "t", retries=1)
    with pytest.raises(ValueError):
        client.status("../../etc/passwd")


def test_logs_sends_offsets_and_limit():
    seen = {}

    def responder(calls, call):
        seen["path"] = call["path"]
        return _json(200, {"stdout": {"next": 5}, "stderr": {"next": 0}})

    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "tok", retries=1)
        client.logs(JOB, stdout_after=12, stderr_after=3, limit=100)
    assert "stdout_after=12" in seen["path"]
    assert "stderr_after=3" in seen["path"]
    assert "limit=100" in seen["path"]


def test_diff_encodes_include_untracked_flag():
    seen = {}

    def responder(calls, call):
        seen["path"] = call["path"]
        return _json(200, {"job_id": JOB, "files": []})

    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "tok", retries=1)
        client.diff(JOB, include_untracked=True)
    assert "include_untracked=1" in seen["path"]


def test_download_writes_file_and_verifies_sha256(tmp_path):
    payload = b"diff --git a/x b/x\n"
    digest = hashlib.sha256(payload).hexdigest()

    def responder(calls, call):
        return 200, {"Content-Type": "text/x-diff", "X-Content-SHA256": digest}, payload

    dest = tmp_path / "artifacts" / "changes.diff"
    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "tok", retries=1)
        meta = client.download(JOB, "patch", dest)
    assert dest.read_bytes() == payload
    assert meta["sha256"] == digest and meta["bytes"] == len(payload)
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_rejects_hash_mismatch_and_leaves_no_file(tmp_path):
    def responder(calls, call):
        return 200, {"X-Content-SHA256": "0" * 64}, b"tampered"

    dest = tmp_path / "x.patch"
    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "tok", retries=1)
        with pytest.raises(bridge_client.BridgeError):
            client.download(JOB, "patch", dest)
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_rejects_unknown_kind(tmp_path):
    client = bridge_client.BridgeClient("http://127.0.0.1:9", "tok", retries=1)
    with pytest.raises(ValueError):
        client.download(JOB, "stdout", tmp_path / "stdout.log")


def test_client_from_env_reads_url_and_token_file(tmp_path, monkeypatch):
    token_file = tmp_path / "bridge-token"
    token_file.write_text("secret-token\n")
    monkeypatch.setenv("ENG_BRIDGE_URL", "http://bridge.internal:8110")
    monkeypatch.setenv("ENG_BRIDGE_TOKEN_FILE", str(token_file))
    client = bridge_client.client_from_env()
    assert client.base_url == "http://bridge.internal:8110"
    assert client.token == "secret-token"
    assert bridge_client.configured() is True


def test_client_from_env_requires_url(monkeypatch):
    monkeypatch.delenv("ENG_BRIDGE_URL", raising=False)
    assert bridge_client.configured() is False
    with pytest.raises(bridge_client.BridgeUnavailable):
        bridge_client.client_from_env()
