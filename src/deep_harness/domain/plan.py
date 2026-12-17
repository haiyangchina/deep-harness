"""Plan-mode contract: read-only exploration producing a reviewable plan.

Plan mode never mutates the workspace. It produces a structured, human-readable
plan with explicit steps, affected paths, risks and verification. Execution is a
separate, later decision; the plan itself carries a digest so an approved plan
can be matched to what is eventually executed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from deep_harness.domain.identity import fingerprint


@dataclass(frozen=True)
class PlanStep:
    action: str
    paths: tuple[str, ...] = ()
    rationale: str = ""


@dataclass
class Plan:
    title: str
    objective: str
    steps: list[PlanStep] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    verification: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)

    @property
    def digest(self) -> str:
        return fingerprint({
            "title": self.title,
            "objective": self.objective,
            "steps": [step.action for step in self.steps],
            "paths": [path for step in self.steps for path in step.paths],
        })

    def render(self) -> str:
        lines = [f"# {self.title}", "", f"Objective: {self.objective}", ""]
        lines.append("## Steps")
        if not self.steps:
            lines.append("- (none)")
        for index, step in enumerate(self.steps, 1):
            paths = ", ".join(step.paths) if step.paths else "(no files)"
            lines.append(f"{index}. {step.action} — {paths}")
            if step.rationale:
                lines.append(f"   - {step.rationale}")
        if self.evidence:
            lines.extend(["", "## Evidence"])
            lines.extend(f"- {item}" for item in self.evidence)
        if self.risks:
            lines.extend(["", "## Risks"])
            lines.extend(f"- {item}" for item in self.risks)
        if self.verification:
            lines.extend(["", "## Verification"])
            lines.extend(f"- {item}" for item in self.verification)
        lines.extend(["", f"Plan digest: {self.digest}"])
        return "\n".join(lines)


PLAN_MODE_READ_TOOLS = frozenset({
    "read", "read_files", "list_files", "search_files", "project_instructions",
    "symbols", "code_navigation",
})

PLAN_MODE_SYSTEM = (
    "You are in plan mode. Explore read-only and produce a reviewable plan. "
    "Do not modify files, run mutating commands, or apply patches. "
    "Return steps with affected paths, risks, verification and the evidence you observed. "
    "Cite path:line. The plan is a proposal; execution requires separate approval."
)


def is_plan_read_tool(name: str) -> bool:
    return name in PLAN_MODE_READ_TOOLS
