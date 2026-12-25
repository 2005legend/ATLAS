"""Structured handoffs. A payload that does not validate never reaches the next agent."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PROVIDERS = ("web", "europepmc", "doaj", "arxiv", "openalex", "wikipedia", "hackernews", "github")


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class Budget(_Model):
    tool_calls: int = Field(default=14, ge=0, le=60)
    seconds: int = Field(default=420, ge=10, le=7200)
    sources: int = Field(default=4, ge=0, le=10)


class Brief(_Model):
    """What every delegated task carries."""
    objective: str = Field(min_length=3, max_length=4000)
    expected_output: str = Field(min_length=3, max_length=1000)
    tools: list[str] = Field(default_factory=list)
    providers: list[str] = Field(default_factory=list)
    budget: Budget = Field(default_factory=Budget)
    stop_when: list[str] = Field(default_factory=list, max_length=6)
    context: dict = Field(default_factory=dict)


class Investigation(_Model):
    title: str = Field(min_length=3, max_length=120)
    question: str = Field(min_length=8, max_length=600)
    providers: list[str] = Field(default_factory=list)

    @field_validator("providers")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        return [p for p in dict.fromkeys(x.lower().strip() for x in v) if p in PROVIDERS]


class Intake(_Model):
    kind: Literal["research", "content", "build", "day_plan"]
    title: str = Field(min_length=3, max_length=120)
    investigations: list[Investigation] = Field(default_factory=list, max_length=6)


class Claim(_Model):
    id: str
    text: str = Field(min_length=5, max_length=600)
    quote: str = Field(min_length=8, max_length=900)
    source: int


class Findings(_Model):
    title: str
    question: str
    claims: list[Claim] = Field(min_length=1)
    gaps: list[str] = Field(default_factory=list)
    stop_reason: str
    dropped_quotes: int = 0


class Agreement(_Model):
    point: str = Field(min_length=3, max_length=600)
    claims: list[str] = Field(min_length=1)


class Position(_Model):
    view: str = Field(min_length=3, max_length=500)
    claims: list[str] = Field(min_length=1)


class Disagreement(_Model):
    topic: str = Field(min_length=3, max_length=300)
    positions: list[Position] = Field(min_length=2)
    assessment: str = Field(default="", max_length=800)


class Comparison(_Model):
    agreements: list[Agreement] = Field(default_factory=list)
    disagreements: list[Disagreement] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high"] = "medium"

    def claim_ids(self) -> set[str]:
        out = {c for a in self.agreements for c in a.claims}
        return out | {c for d in self.disagreements for p in d.positions for c in p.claims}


class Draft(_Model):
    artifact: int
    version: int
    cited: list[int]


class Issue(_Model):
    where: str = Field(default="", max_length=400)
    problem: str = Field(min_length=3, max_length=600)
    severity: Literal["low", "medium", "high"] = "medium"


class Verdict(_Model):
    verdict: Literal["pass", "revise"]
    issues: list[Issue] = Field(default_factory=list, max_length=20)
    summary: str = Field(default="", max_length=800)


class BuildPlan(_Model):
    title: str = Field(min_length=3, max_length=120)
    objective: str = Field(min_length=20, max_length=3500)
    steps: list[str] = Field(min_length=1, max_length=24)          # the prompt asks for 8; a longer good plan is not thrown away
    acceptance: list[str] = Field(min_length=1, max_length=12)
    risks: list[str] = Field(default_factory=list, max_length=8)
    verify: str = Field(default="", max_length=300)          # one command, run in the sandbox; it must exit 0

    @field_validator("verify")
    @classmethod
    def _one_line(cls, v: str) -> str:
        return " ".join(v.split()).strip("`")


class PlanBlock(_Model):
    time: str = Field(max_length=40)
    what: str = Field(min_length=2, max_length=200)
    why: str = Field(default="", max_length=240)


class PlanAction(_Model):
    kind: Literal["task_add", "reminder_add"]
    title: str = Field(min_length=2, max_length=200)
    when: str = Field(default="", max_length=80)


class DayPlan(_Model):
    summary: str = Field(min_length=3, max_length=600)
    blocks: list[PlanBlock] = Field(min_length=1, max_length=14)
    actions: list[PlanAction] = Field(default_factory=list, max_length=8)


class BuildResult(_Model):
    execution: int
    exit_code: int | None = None
    branch: str = ""


HANDOFFS: dict[str, type[_Model]] = {
    "intake": Intake, "findings": Findings, "comparison": Comparison, "draft": Draft, "verdict": Verdict,
    "build_plan": BuildPlan, "day_plan": DayPlan, "build_result": BuildResult,
}
