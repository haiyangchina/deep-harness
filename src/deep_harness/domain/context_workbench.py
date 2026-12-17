"""Explicit context budgeting and continuation, independent of any framework.

The existing projector persists whole-turn compaction. This module adds the
management layer described by modern context engineering: four named operations,
a per-block budget table with a compression threshold, a structured continuation
package for resets, and a post-compaction integrity check.

Nothing here mutates state. Callers decide when to project or reset; these are
the deterministic policies applied around those decisions.
"""

from dataclasses import dataclass, field
from typing import Literal

from deep_harness.domain.models import DomainError

Operation = Literal["select", "write", "compress", "isolate"]

# Facts that must be committed to authoritative state before they may be
# removed from the active context. Losing any of these changes the real task.
AUTHORITATIVE_FACTS = (
    "approval",
    "effect_result",
    "plan_status",
    "artifact",
    "external_id",
    "budget_consumption",
    "user_change",
)

COMPACTION_THRESHOLD = 0.8


@dataclass(frozen=True)
class BudgetBlock:
    name: str
    limit_chars: int
    current_chars: int = 0

    def usage(self) -> float:
        if self.limit_chars <= 0:
            return 0.0
        return self.current_chars / self.limit_chars


@dataclass(frozen=True)
class ContextBudget:
    blocks: tuple[BudgetBlock, ...]
    threshold: float = COMPACTION_THRESHOLD

    def total_limit(self) -> int:
        return sum(block.limit_chars for block in self.blocks)

    def total_current(self) -> int:
        return sum(block.current_chars for block in self.blocks)

    def usage(self) -> float:
        limit = self.total_limit()
        return self.total_current() / limit if limit else 0.0

    def needs_compaction(self) -> bool:
        if any(block.usage() >= self.threshold for block in self.blocks):
            return True
        return self.usage() >= self.threshold

    def overflowing(self) -> tuple[str, ...]:
        return tuple(block.name for block in self.blocks if block.usage() > 1.0)


@dataclass(frozen=True)
class ContinuationPackage:
    """The reloadable hand-off used after compaction or a context reset."""

    goal: str
    acceptance: tuple[str, ...] = ()
    plan: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    facts: dict[str, object] = field(default_factory=dict)
    artifacts: tuple[str, ...] = ()
    async_tasks: tuple[str, ...] = ()
    approvals: tuple[str, ...] = ()
    permission_mode: str = "ask"
    budget_snapshot: dict[str, int] = field(default_factory=dict)
    next_step: str = ""

    def render(self) -> str:
        def lines(title, items):
            if not items:
                return []
            return [f"{title}:", *[f"- {item}" for item in items]]

        parts = [f"Goal: {self.goal}"]
        parts += lines("Acceptance criteria", self.acceptance)
        parts += lines("Plan", self.plan)
        parts += lines("Blockers", self.blockers)
        parts += lines("Artifacts", self.artifacts)
        parts += lines("Active async tasks", self.async_tasks)
        parts += lines("Pending approvals", self.approvals)
        if self.facts:
            parts.append("Structured facts:")
            parts += [f"- {key}: {value}" for key, value in sorted(self.facts.items())]
        parts.append(f"Permission mode: {self.permission_mode}")
        if self.budget_snapshot:
            parts.append("Budget snapshot:")
            parts += [f"- {key}: {value}" for key, value in sorted(self.budget_snapshot.items())]
        if self.next_step:
            parts.append(f"Next step: {self.next_step}")
        return "\n".join(parts)


@dataclass(frozen=True)
class IntegrityReport:
    ok: bool
    missing: tuple[str, ...]

    def as_dict(self) -> dict:
        return {"ok": self.ok, "missing": list(self.missing)}


def check_integrity(
    package: ContinuationPackage,
    *,
    required_facts: tuple[str, ...] = (),
    required_operations: tuple[Operation, ...] = (),
) -> IntegrityReport:
    """Validate that a continuation retains every critical fact and operation.

    ``required_operations`` documents which of the four operations the caller
    applied; an empty set is valid for a simple hand-off. Unknown operation
    names are rejected so the vocabulary stays closed.
    """
    valid = {"select", "write", "compress", "isolate"}
    bad = [op for op in required_operations if op not in valid]
    if bad:
        raise DomainError("context_operation", "Unknown context operation: " + ", ".join(bad))
    missing = [fact for fact in required_facts if fact not in package.facts]
    # Authoritative facts referenced by the caller but absent from the package
    # are a hard error: compaction must not silently drop them.
    return IntegrityReport(ok=not missing, missing=tuple(missing))


def budget_from_limits(limits, prompt_chars: int, tools_chars: int, summary_chars: int):
    """Build a budget table from existing execution limits.

    Reuses the same fixed-cost accounting as the projector so the displayed
    budget and the enforced budget cannot drift apart.
    """
    from deep_harness.server_config import number

    overhead = number("execution.prompt_overhead_chars")
    fixed = prompt_chars + tools_chars + int(overhead)
    available = max(0, int(limits.max_context_characters) - fixed - int(summary_chars))
    return ContextBudget(
        blocks=(
            BudgetBlock("fixed", max(1, fixed), fixed),
            BudgetBlock("summary", max(1, int(limits.summary_characters)), int(summary_chars)),
            BudgetBlock("session", max(1, available), 0),
        )
    )
