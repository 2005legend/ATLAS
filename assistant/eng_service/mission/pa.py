"""The assistant service (tasks, habits, reminders). Reading is a tool; writing happens only for approved actions."""
from __future__ import annotations

import httpx

from . import config
from .llm import Outage


class Rejected(Exception):
    """The assistant refused the request (for example an unparseable time). Nothing was saved."""


class Ambiguous(Exception):
    """We cannot tell whether the write happened. It must not be repeated automatically."""


class Assistant:
    READS = {"agenda": "/agenda?days=2", "habits": "/habits", "followups": "/followups", "calendar": "/calendar?day=today&days=2"}

    def __init__(self, url: str, token: str, transport: httpx.BaseTransport | None = None):
        self.http = httpx.Client(base_url=url, timeout=15, transport=transport,
                                 headers={"Authorization": f"Bearer {token}"})

    def close(self) -> None:
        self.http.close()

    def read(self, what: str) -> dict:
        try:
            r = self.http.get(self.READS[what])
        except httpx.HTTPError as e:
            raise Outage(f"assistant service: {type(e).__name__}") from None
        if r.status_code != 200:
            raise Outage(f"assistant service: HTTP {r.status_code}")
        return r.json()

    def write(self, path: str, body: dict) -> dict:
        try:
            r = self.http.post(path, json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise Outage(f"assistant service: {type(e).__name__}") from None     # never reached it
        except httpx.HTTPError as e:
            raise Ambiguous(f"assistant service: {type(e).__name__}") from None
        if r.status_code >= 500:
            raise Ambiguous(f"assistant service: HTTP {r.status_code}")
        if r.status_code >= 400:
            raise Rejected(str(r.json().get("detail", r.status_code))[:300])
        return r.json()


def from_env() -> Assistant | None:
    token = config.read_secret(config.secret_file("MISSION_PA_TOKEN_FILE", "/data/pa/token"))
    return Assistant(config.env("MISSION_PA_URL", "http://127.0.0.1:8100"), token) if token else None
