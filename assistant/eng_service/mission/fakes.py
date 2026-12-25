"""Scripted model, web, assistant and bridge for tests and offline evaluations. No network, fully repeatable."""
from __future__ import annotations

import json
import re

from . import llm, pa, web

PAGES = {
    "https://a.example/one": ("Alpha study", "Background text. In our tests the small model reached 71 percent accuracy on the reasoning benchmark. "
                                             "Fine-tuning took nine hours on one GPU, which the authors call affordable for most labs."),
    "https://b.example/two": ("Beta report", "Introduction. The small model reached only 48 percent accuracy when the questions were reworded. "
                                             "The authors conclude that small models memorise patterns and do not reason reliably."),
    "https://c.example/three": ("Gamma notes", "Practitioners report that running the model locally costs nothing beyond electricity and hardware. "
                                               "Latency stayed below two seconds on a laptop with eight gigabytes of memory."),
}
QUOTES = {
    "Alpha": ("The small model reached 71 percent accuracy.", "the small model reached 71 percent accuracy on the reasoning benchmark"),
    "Beta": ("Accuracy fell to 48 percent on reworded questions.", "reached only 48 percent accuracy when the questions were reworded"),
    "Gamma": ("Running locally costs only electricity and hardware.", "running the model locally costs nothing beyond electricity and hardware"),
}


class FakeWeb(web.Web):
    def __init__(self, pages=PAGES):
        self.pages, self.searches, self.fetched, self.fail = pages, [], [], set()

    def providers(self):
        return ["wikipedia", "arxiv", "hackernews"]

    def search(self, provider, query, limit=5):
        self.searches.append((provider, query))
        if provider in self.fail:
            raise web.ToolError(f"{provider}: HTTP 503")
        return [web.Hit(provider, t, u, x[:80], "2026-01-02") for u, (t, x) in self.pages.items()]

    def fetch(self, url):
        self.fetched.append(url)
        title, text = self.pages[url]
        return web.Page(url, title, text, bool(web.INJECTION.search(text)))

    def close(self):
        pass


class FakeLLM:
    """Answers by role. `script[role]` may hold a list of replies (or exceptions) used before the default one."""

    endpoints: list = []

    def __init__(self, **script):
        self.script, self.calls, self.gate = {k: list(v) for k, v in script.items()}, [], None

    @staticmethod
    def role(system: str) -> str:
        for key, mark in (("intake", "chief of staff"), ("queries", "Write search queries"), ("pick", "Choose the results"),
                          ("extract", "Extract up to"), ("compare", "You compare research"), ("write", "precise writer"),
                          ("review_build", "review a diff"), ("review", "independent reviewer"), ("day_plan", "plan one person's day"),
                          ("build_plan", "plan one coding job")):
            if mark in system:
                return key
        raise AssertionError("unknown prompt: " + system[:80])

    def chat(self, tier, system, user, max_tokens=0):
        role = self.role(system)
        self.calls.append((role, user))
        if self.gate:
            self.gate(role)
        out = self.script[role].pop(0) if self.script.get(role) else getattr(self, "_" + role)(user)
        if isinstance(out, Exception):
            raise out
        return llm.Reply(out if isinstance(out, str) else json.dumps(out), "fake-model", 100, 50)

    def _intake(self, u):
        kind = re.search(r"Requested kind: (\w+)", u)[1]
        return {"kind": "research" if kind == "auto" else kind, "title": "Do small models reason?", "investigations": [
            {"title": "Benchmark results", "question": "How accurate are small models on reasoning benchmarks?", "providers": ["arxiv"]},
            {"title": "Evidence against", "question": "Which experiments show failures after rewording prompts?", "providers": ["wikipedia"]},
            {"title": "Practical cost", "question": "Is running such systems locally affordable for students?", "providers": ["hackernews"]}]}

    def _queries(self, u):
        return {"queries": [{"provider": p, "query": "small model reasoning"} for p in ("arxiv", "wikipedia", "hackernews")]}

    def _pick(self, u):
        return {"pick": [0, 1, 2]}

    def _extract(self, u):
        name = re.search(r'<source title="(\w+)', u)[1]
        claim, quote = QUOTES[name]
        return {"claims": [{"claim": claim, "quote": quote}]}

    def _compare(self, u):
        ids = re.findall(r"^(T\d+C\d+) \[(\w+)", u, re.M)
        a, b = next(i for i, n in ids if n == "Alpha"), next((i for i, n in ids if n == "Beta"), None)
        dis = [{"topic": "Accuracy", "positions": [{"view": "71 percent", "claims": [a]}, {"view": "48 percent", "claims": [b]}],
                "assessment": "Different question wording."}] if b else []
        return {"agreements": [{"point": "Accuracy was measured", "claims": [a]}], "disagreements": dis, "gaps": ["No data on Hindi"],
                "confidence": "medium"}

    def _write(self, u):
        n = {t: k for k, t in re.findall(r"^\[(\d+)\] (\w+)", u, re.M)}
        parts = [f"Small models reach 71 percent accuracy on a reasoning benchmark [{n['Alpha']}]."]
        if "Beta" in n:
            parts.append(f"## Where sources disagree\n\nAnother study disagrees and measured 48 percent after rewording [{n['Beta']}].")
        return "\n\n".join(parts + ["## What we don't know\n\nNothing was found about Hindi."])

    def _review(self, u):
        return {"verdict": "pass", "issues": [], "summary": "Both numbers match their quotes."}

    def _day_plan(self, u):
        return {"summary": "Finish the lab report first.", "blocks": [{"time": "14:00-15:30", "what": "Lab report", "why": "due today"}],
                "actions": [{"kind": "task_add", "title": "Buy printer paper", "when": "tomorrow 10am"},
                            {"kind": "reminder_add", "title": "Submit lab report", "when": "today 9pm"}]}

    def _build_plan(self, u):
        return {"title": "Add a version endpoint", "objective": "Add GET /version to the assistant service and a test for it.",
                "steps": ["Read app.py", "Add the route"], "acceptance": ["pytest passes"], "risks": []}

    def _review_build(self, u):
        return {"verdict": "pass", "issues": [], "summary": "Adds the endpoint and a test."}


class FakePA:
    """An assistant service that remembers what was written. `fail` holds exceptions to raise first."""

    def __init__(self):
        self.writes, self.fail = [], []

    def read(self, what):
        return {"agenda": {"overdue": [], "today": [{"id": 1, "title": "Lab report", "due": "today 18:00"}]},
                "habits": {"habits": [{"name": "Gym"}]}, "followups": {"followups": []}, "calendar": {"connected": False, "events": []}}[what]

    def write(self, path, body):
        if self.fail:
            raise self.fail.pop(0)
        self.writes.append((path, body))
        return {"id": len(self.writes), "due": body.get("due") or body.get("when")}


__all__ = ["FakeWeb", "FakeLLM", "FakePA", "PAGES", "pa"]
