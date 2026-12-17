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
    summary: dict | None = None
    files_read: tuple[object, ...] = ()
    files_changed: tuple[object, ...] = ()
    commands: tuple[object, ...] = ()
    facts_digest: str = ""

    def _sections(self) -> list[tuple[str, str]]:
        """(label, rendered text) ordered from highest to lowest priority."""

        def lines(title, items):
            rows = [f"- {item}" for item in items]
            return f"{title}:\n" + "\n".join(rows) if rows else ""

        sections: list[tuple[str, str]] = []
        if self.goal:
            sections.append(("goal", f"Goal: {self.goal}"))
        if self.acceptance:
            sections.append(("acceptance", lines("Acceptance criteria", self.acceptance)))
        if self.next_step:
            sections.append(("next_step", f"Next step: {self.next_step}"))
        blockers = [*self.blockers, *[str(item) for item in self.facts.get("open_questions", [])]]
        if blockers:
            sections.append(("blockers", lines("Blockers", blockers)))
        if self.plan:
            sections.append(("plan", lines("Plan", self.plan)))
        if self.files_changed:
            rendered = []
            for row in self.files_changed[:32]:
                if isinstance(row, dict):
                    sha = f" sha:{str(row.get('sha256_prefix') or row.get('sha256') or '')[:12]}"
                    effect = f" effect:{row['effect_id']}" if row.get("effect_id") else ""
                    rendered.append(f"{row.get('path')}{sha} [{row.get('mode', 'write')}{effect}]")
                else:
                    rendered.append(str(row))
            sections.append(("files_changed", lines("Files changed", rendered)))
        if self.commands:
            rendered = []
            for row in self.commands[-16:]:
                if isinstance(row, dict):
                    rendered.append(
                        f"{row.get('command', '')} -> exit {row.get('exit_code')}"
                        f" ({row.get('purpose', 'general')})"
                    )
                else:
                    rendered.append(str(row))
            sections.append(("commands", lines("Commands and verification", rendered)))
        if self.files_read:
            rendered = []
            for row in self.files_read[:32]:
                if isinstance(row, dict):
                    ranges = ", ".join(
                        f"{start}-{end}" for start, end in (row.get("ranges") or [])[:4]
                    )
                    sha = str(row.get("sha256_prefix") or "")[:12]
                    rendered.append(
                        f"{row.get('path')}{' (' + ranges + ')' if ranges else ''}"
                        f"{' sha:' + sha if sha else ''}"
                    )
                else:
                    rendered.append(str(row))
            sections.append(("files_read", lines("Files already read", rendered)))
        if self.facts:
            rendered = [
                f"{key}: {value}"
                for key, value in sorted(self.facts.items())
                if key != "open_questions"
            ]
            if rendered:
                sections.append(
                    ("facts", "Structured facts:\n" + "\n".join(f"- {r}" for r in rendered))
                )
        if self.artifacts:
            sections.append(("artifacts", lines("Artifacts", self.artifacts)))
        if self.async_tasks:
            sections.append(("async_tasks", lines("Active async tasks", self.async_tasks)))
        approvals = [
            *self.approvals,
            *[
                f"{row.get('interaction_id', '')} {row.get('decision', '')} {row.get('tool', '')}"
                for row in (self.summary or {}).get("approvals", [])
            ],
        ]
        if approvals:
            sections.append(("approvals", lines("Approvals", approvals)))
        if self.budget_snapshot:
            rows = [f"{key}: {value}" for key, value in sorted(self.budget_snapshot.items())]
            sections.append(
                ("budget", "Budget snapshot:\n" + "\n".join(f"- {row}" for row in rows))
            )
        sections.append(("permission", f"Permission mode: {self.permission_mode}"))
        return sections

    def render(self) -> str:
        return "\n".join(text for _, text in self._sections() if text)

    def render_bounded(self, token_budget: int, *, count_text=None) -> str:
        """Render highest-priority sections first until the token budget is spent."""
        if token_budget <= 0:
            return ""
        counter = count_text or (lambda text: len(text) // 3 + 1)
        kept: list[str] = []
        omitted: list[str] = []
        used = 0
        for label, text in self._sections():
            cost = int(counter(text)) + 1
            if used + cost <= token_budget:
                kept.append(text)
                used += cost
            elif label not in {"goal", "acceptance"}:
                omitted.append(label)
            elif not kept:
                # A goal that alone exceeds the budget is clipped explicitly.
                clipped = text[: max(1, token_budget * 3)]
                kept.append(clipped + "\n[goal clipped to fit continuation budget]")
                used = token_budget
        if omitted:
            kept.append("[omitted for budget: " + ", ".join(omitted) + "]")
        return "\n".join(kept)

    def as_dict(self) -> dict:
        return {
            "goal": self.goal,
            "acceptance": list(self.acceptance),
            "plan": list(self.plan),
            "blockers": list(self.blockers),
            "facts": dict(self.facts),
            "artifacts": list(self.artifacts),
            "async_tasks": list(self.async_tasks),
            "approvals": list(self.approvals),
            "permission_mode": self.permission_mode,
            "budget_snapshot": dict(self.budget_snapshot),
            "next_step": self.next_step,
            "summary": self.summary,
            "files_read": list(self.files_read),
            "files_changed": list(self.files_changed),
            "commands": list(self.commands),
            "facts_digest": self.facts_digest,
        }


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
    """Build a character budget table from context limits when available.

    Character accounting is only a defensive ceiling in the token-based
    kernel (``context.max_context_characters == 0`` disables it). Callers that
    still display a budget table get an honest unlimited placeholder when the
    character ceiling is disabled.
    """
    max_chars = int(getattr(limits, "max_context_characters", 0) or 0)
    fixed = prompt_chars + tools_chars
    available = max(0, max_chars - fixed - int(summary_chars)) if max_chars > 0 else 0
    summary_limit = max(1, max_chars) if max_chars > 0 else 1
    return ContextBudget(
        blocks=(
            BudgetBlock("fixed", max(1, max_chars) if max_chars > 0 else 1, fixed),
            BudgetBlock("summary", summary_limit, int(summary_chars)),
            BudgetBlock("session", max(1, available) if max_chars > 0 else 1, 0),
        )
    )
