"""Sub-agent orchestration modes and summary-return contracts.

These are framework-free policies that describe how delegated workers relate
to their parent run and what they may return. Enforcement of tool grants and
budgets stays in the existing delegation ledger; this module supplies the
mode contract, a bounded summary schema, and an adversarial verification plan
that separates the executor from the checker.
"""

from __future__ import annotations

from dataclasses import dataclass, field

DELEGATION_MODES = ("fork", "teammate", "worktree")

# Research workers must return a bounded summary, never full file bodies.
SUMMARY_FIELDS = ("files", "findings", "limitations")
MAX_SUMMARY_FILES = 20
MAX_SUMMARY_CHARS = 4000


@dataclass(frozen=True)
class DelegationMode:
    name: str
    inherits_context: bool
    isolated_worktree: bool
    communicates_by_file: bool
    description: str


MODES: dict[str, DelegationMode] = {
    "fork": DelegationMode(
        "fork", True, False, False,
        "Inherit the parent context; run a parallel branch of the same task.",
    ),
    "teammate": DelegationMode(
        "teammate", False, False, True,
        "Independent context; communicate through durable files, not shared memory.",
    ),
    "worktree": DelegationMode(
        "worktree", False, True, False,
        "Independent git worktree; changes stay isolated until explicitly merged.",
    ),
}


def resolve_mode(name: str | None) -> DelegationMode:
    """Resolve a mode name, defaulting to fork semantics for compatibility."""
    if name is None:
        return MODES["fork"]
    if name not in MODES:
        raise ValueError(f"Unknown delegation mode: {name}")
    return MODES[name]


@dataclass
class ResearchSummary:
    files: list[str] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)

    def validate(self) -> None:
        if len(self.files) > MAX_SUMMARY_FILES:
            raise ValueError("Too many files in research summary")
        if not any((self.files, self.findings)):
            raise ValueError("Research summary needs files or findings")

    def render(self) -> str:
        import json

        payload = {
            "files": self.files[:MAX_SUMMARY_FILES],
            "findings": self.findings,
            "limitations": self.limitations,
        }
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(text) > MAX_SUMMARY_CHARS:
            raise ValueError("Research summary exceeds the character budget")
        return text


RESEARCH_RETURN_CONTRACT = (
    "Return ONLY a compact JSON object with keys: files (ranked relative paths), "
    "findings (one line each, cite path:line), limitations. Do not return full file "
    f"contents. At most {MAX_SUMMARY_FILES} files and {MAX_SUMMARY_CHARS} characters."
)


@dataclass(frozen=True)
class VerificationPlan:
    """Execute-then-check split: a fresh checker judges executor output."""

    executor_task: str
    checker_task: str
    spec: str

    def checker_prompt(self, executor_result: str) -> str:
        return (
            f"You are an independent checker. Specification:\n{self.spec}\n\n"
            f"Executor result:\n{executor_result}\n\n"
            "Judge only against the specification and observable evidence. "
            "Return pass or fail with concise reasons and evidence paths."
        )


def adversarial_plan(task: str, spec: str) -> VerificationPlan:
    return VerificationPlan(
        executor_task=task,
        checker_task=f"Verify the following task against the specification: {task}",
        spec=spec,
    )


def parse_research_summary(text: str) -> ResearchSummary | None:
    """Parse a research worker's JSON summary when it matches the contract.

    Returns ``None`` for non-conforming output so the caller can decide whether
    to enforce the contract (strict) or keep the free-form answer (lenient).
    This keeps the return path bounded without trusting unvalidated model text.
    """
    import json

    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    extra = set(payload) - set(SUMMARY_FIELDS)
    if extra:
        return None
    files = payload.get("files", [])
    findings = payload.get("findings", [])
    limitations = payload.get("limitations", [])
    if not all(isinstance(x, list) and all(isinstance(i, str) for i in x)
               for x in (files, findings, limitations)):
        return None
    summary = ResearchSummary(files=files, findings=findings, limitations=limitations)
    try:
        summary.validate()
        summary.render()
    except ValueError:
        return None
    return summary


def parse_checker_verdict(text: str) -> tuple[str, str]:
    """Extract a pass/fail verdict and reasons from a checker's free-form answer."""
    lowered = text.lower()
    fail_markers = ("fail", "rejected", "does not satisfy", "incorrect")
    passed = not any(marker in lowered for marker in fail_markers)
    return ("pass" if passed else "fail"), text[:2000]


def mode_prompt_suffix(mode: DelegationMode, *, kind: str) -> str:
    """Return the extra instruction injected into a child's frozen prompt."""
    parts: list[str] = []
    if kind == "research":
        parts.append(RESEARCH_RETURN_CONTRACT)
    if mode.communicates_by_file:
        parts.append(
            "Work with an independent context. Record durable findings in files under "
            "the task workspace rather than assuming the parent can see your reasoning."
        )
    if mode.isolated_worktree:
        parts.append(
            "Your changes live in an isolated git worktree; they are not visible to "
            "the parent until explicitly merged."
        )
    return "\n\n".join(parts)


def should_verify(mode: DelegationMode, *, kind: str, verify: bool) -> bool:
    """Adversarial verification is opt-in and only meaningful for implementation work."""
    return bool(verify) and kind == "coding"

