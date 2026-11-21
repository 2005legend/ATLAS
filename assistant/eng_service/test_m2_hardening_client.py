"""Hardening: rejected credentials are an outage (never a job failure), and a short-budget status call."""
from __future__ import annotations

import socket
import threading
import time

import pytest

import bridge_client
from test_m2_bridge_client import JOB, Stub, _json


@pytest.mark.parametrize("status", [401, 403])
def test_credential_rejection_is_an_outage_and_is_not_retried(status):
    def responder(calls, call):
        return _json(status, {"detail": "invalid or missing bearer token"})

    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "wrong", retries=3, backoff=0.0)
        with pytest.raises(bridge_client.BridgeAuthError) as info:
            client.status(JOB)
        assert len(stub.calls) == 1                      # retrying a bad token cannot help
    assert isinstance(info.value, bridge_client.BridgeUnavailable)
    assert info.value.status == status and "credentials rejected" in str(info.value)


@pytest.mark.parametrize("status", [400, 422])
def test_other_client_errors_stay_permanent_rejections(status):
    def responder(calls, call):
        return _json(status, {"detail": "invalid branch name"})

    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "tok", retries=3, backoff=0.0)
        with pytest.raises(bridge_client.BridgeError) as info:
            client.status(JOB)
    assert not isinstance(info.value, bridge_client.BridgeUnavailable)


def test_artifact_download_credential_rejection_is_an_outage(tmp_path):
    def responder(calls, call):
        return _json(401, {"detail": "invalid or missing bearer token"})

    dest = tmp_path / "x.patch"
    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "wrong", retries=3, backoff=0.0)
        with pytest.raises(bridge_client.BridgeAuthError):
            client.download(JOB, "patch", dest)
        assert len(stub.calls) == 1
    assert not dest.exists()


@pytest.mark.parametrize("status,exc", [(404, bridge_client.BridgeNotFound), (503, bridge_client.BridgeUnavailable),
                                        (422, bridge_client.BridgeError)])
def test_artifact_download_maps_every_error_status_to_a_typed_exception(tmp_path, status, exc):
    """Regression: a streamed error body used to raise httpx.ResponseNotRead instead of a bridge error."""
    def responder(calls, call):
        return _json(status, {"detail": "nope"})

    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "tok", retries=2, backoff=0.0)
        with pytest.raises(exc):
            client.download(JOB, "patch", tmp_path / "x.patch")
        assert len(stub.calls) == (2 if status == 503 else 1)         # only 5xx/429 are retried
    assert not (tmp_path / "x.patch").exists()


def test_quick_status_makes_a_single_attempt_even_when_the_client_retries():
    def responder(calls, call):
        return _json(503, {"detail": "busy"})

    with Stub(responder) as stub:
        client = bridge_client.BridgeClient(stub.url, "tok", retries=3, backoff=0.0)
        with pytest.raises(bridge_client.BridgeUnavailable):
            client.quick_status(JOB)
        assert len(stub.calls) == 1
        with pytest.raises(bridge_client.BridgeUnavailable):
            client.status(JOB)
        assert len(stub.calls) == 4                       # the normal call still retries 3 times


def test_quick_status_gives_up_quickly_on_a_bridge_that_never_answers():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    held = []
    threading.Thread(target=lambda: held.append(srv.accept()), daemon=True).start()
    client = bridge_client.BridgeClient(f"http://127.0.0.1:{srv.getsockname()[1]}", "tok", timeout=30, retries=3)
    client.QUICK_TIMEOUT = 0.5
    started = time.monotonic()
    with pytest.raises(bridge_client.BridgeUnavailable):
        client.quick_status(JOB)
    assert time.monotonic() - started < 3.0               # not 30 s x 3
    srv.close()
