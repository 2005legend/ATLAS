"""Who is on the team. This is the enforced definition (tools and concurrency), and what the Team page shows."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class Agent:
    key: str
    name: str
    role: str
    color: str
    room: str
    vm: int
    tier: str                      # model tier: smart | fast | none | dsh
    tools: tuple[str, ...]
    about: str
    inputs: str
    outputs: str
    memory: str
    may: str
    may_not: str
    schedule: str = "On demand"
    concurrency: int = 1
    task_kinds: tuple[str, ...] = field(default=())


TEAM: dict[str, Agent] = {a.key: a for a in (
    Agent("atlas", "Atlas", "Chief of Staff", "#a855f7", "Command HQ", 1, "smart", (),
          "Receives goals from Telegram and the dashboard, breaks them into distinct pieces, hands them out and reports back.",
          "A goal in plain words, plus relevant team memory", "A workflow of tasks with briefs; the final result message",
          "Reads and writes team memory (one line per finished goal)", "Create tasks, queue a result message",
          "Browse the web, run code, approve anything", "Always on", 2, ("intake",)),
    Agent("compass", "Compass", "Planner", "#2dd4bf", "Planning Room", 1, "smart", ("pa_read", "code_read"),
          "Turns your open tasks, habits and follow-ups into a day plan, and coding goals into a build plan you can approve.",
          "Agenda and habits from the assistant, or a coding goal", "Day plan or build plan with proposed actions",
          "Reads team memory", "Read the assistant's data", "Add or change tasks without your approval",
          "On demand (daily plan optional)", 1, ("day_plan", "build_plan")),
    Agent("scout", "Scout", "Researcher", "#3b82f6", "Observatory", 1, "fast", ("search", "fetch"),
          "Investigates one question at a time: searches allowed sources, reads them, and returns claims with exact quotes.",
          "One investigation brief", "Findings: claims, quotes, sources, gaps", "None: starts fresh for every brief",
          "Read public web pages from allowed sources", "Write anything, reach private addresses",
          "On demand (daily scan optional)", 3, ("investigate",)),
    Agent("sage", "Sage", "Analyst", "#ec4899", "Research Lab", 1, "smart", (),
          "Compares what the investigations found: where sources agree, where they disagree, and what is missing.",
          "All findings of a goal", "Comparison: agreements, disagreements, gaps", "None", "Read findings",
          "Browse, add claims of its own", "On demand", 1, ("compare",)),
    Agent("quill", "Quill", "Writer", "#f97316", "Studio", 1, "smart", (),
          "Writes the consolidated report or content draft, citing a source for every factual statement.",
          "Comparison, claims, and review notes on a revision", "A cited draft (new version each time)", "None",
          "Write drafts", "Publish, or cite something that was not collected", "On demand", 1, ("write",)),
    Agent("forge", "Forge", "Builder", "#eab308", "Workshop", 2, "dsh", ("dsh",),
          "Runs an approved build plan with the DeepSeek harness on VM 2, on its own Git branch in a sandbox.",
          "An approved build plan", "A branch, its diff and logs", "None: every job gets a fresh workspace",
          "Edit files in its own worktree", "Touch main, merge, push, reach the network", "On demand", 2, ("build",)),
    Agent("argus", "Argus", "Reviewer", "#22c55e", "Review Room", 1, "smart", ("diff_read",),
          "Checks every citation against the collected quotes and reads every diff before you see it.",
          "A draft with its claims, or a diff with its plan", "Verdict with specific issues", "None",
          "Send work back for revision (at most twice)", "Edit the work, or approve on your behalf", "On demand", 1,
          ("review", "review_build")),
    Agent("pulse", "Pulse", "Operations", "#ef4444", "Server Room", 1, "none", ("health",),
          "Checks the VMs, model gateway, bridge and assistant, and flags stuck or repeatedly failing work.",
          "Health endpoints and the task tables", "Health status, stuck-work list, improvement proposals", "Health history",
          "Read status", "Restart or change services", "Every 30 min", 1, ()),
)}

AGENT_FOR_KIND = {k: a.key for a in TEAM.values() for k in a.task_kinds}


def public(key: str) -> dict:
    return asdict(TEAM[key])
