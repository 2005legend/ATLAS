"""Who may use the dashboard: this laptop and the owner's phones, nobody else."""
import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest
import server

ME = "laptop.tail.ts.net"
STATUS = {"Self": {"DNSName": ME + ".", "UserID": 1, "TailscaleIPs": ["100.1.1.1"]}, "Peer": {
    "a": {"UserID": 1, "OS": "android", "TailscaleIPs": ["100.1.1.2"]}, "b": {"UserID": 1, "OS": "linux", "TailscaleIPs": ["100.1.1.3"]},
    "c": {"UserID": 2, "OS": "android", "TailscaleIPs": ["100.1.1.4"]}, "d": {"UserID": 1, "OS": "android", "Tags": ["tag:x"], "TailscaleIPs": ["100.1.1.5"]}}}


@pytest.fixture
def ask(monkeypatch):
    class Done:
        stdout = json.dumps(STATUS).encode()
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: Done)
    monkeypatch.setattr(server, "PHONE", True)
    server._seen["at"] = 0.0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def go(path="/mission", method="GET", **headers):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
        c.putrequest(method, path, skip_host=True)
        for k, v in headers.items():
            for x in v if isinstance(v, list) else [v]:
                c.putheader(k.replace("_", "-"), x)
        c.endheaders()
        return c.getresponse().status
    yield go
    srv.shutdown()


HOST = f"{ME}:{server.PORT}"


def test_laptop_and_phone_get_in(ask):
    assert ask(Host=server.LOCAL[0]) == 200 and ask(Host=HOST, X_Forwarded_For="100.1.1.2") == 200
    assert ask(Host=f"laptop:{server.PORT}", X_Forwarded_For="100.1.1.2") == 200


@pytest.mark.parametrize("ip", ["100.1.1.3", "100.1.1.4", "100.1.1.5", "8.8.8.8", "", ["100.1.1.2", "100.1.1.3"], "100.1.1.2, 100.1.1.3"])
def test_vms_strangers_and_forged_addresses_do_not(ask, ip):
    assert ask(Host=HOST, X_Forwarded_For=ip) == 403 and ask(Host=server.LOCAL[0], X_Forwarded_For=ip) == 403
    assert ask("/eng/approvals/1", "POST", Host=HOST, X_Forwarded_For=ip) == 403


def test_other_names_and_pages_do_not(ask):
    assert ask(Host="evil.example") == 403 and ask(Host=HOST) == 403 and ask(Host="evil.example", X_Forwarded_For="100.1.1.2") == 403
    assert ask(Host=server.LOCAL[0], Tailscale_User_Login="me") == 403
    for o in ("http://evil.example", "https://" + HOST, "http://" + server.LOCAL[0]):
        assert ask("/eng/approvals/1", "POST", Host=HOST, X_Forwarded_For="100.1.1.2", Origin=o) == 403


def test_off_unless_asked_for(ask, monkeypatch):
    monkeypatch.setattr(server, "PHONE", False)
    assert ask(Host=HOST, X_Forwarded_For="100.1.1.2") == 403 and ask(Host=server.LOCAL[0]) == 200


def test_no_tailscale_answer_means_no(ask, monkeypatch):
    def broken(*a, **k):
        raise OSError
    monkeypatch.setattr(server.subprocess, "run", broken)
    assert ask(Host=HOST, X_Forwarded_For="100.1.1.2") == 403
