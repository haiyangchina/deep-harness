"""Framework-independent evaluation value types.

Evaluation targets the model + Harness combination: correctness alone hides
regressions in tool efficiency, latency and cost. These types carry the full
evidence so a judge can be deterministic, versioned and replayable.
"""

from dataclasses import dataclass, field
from typing import Literal

from deep_harness.domain.models import DomainError

Verdict = Literal["pass", "fail", "uncertain"]


@dataclass(frozen=True)
class RubricCriterion:
    key: str
    description: str
    weight: float = 1.0

    def __post_init__(self):
        if not self.key or not self.description or self.weight <= 0:
            raise DomainError(
                "rubric_invalid", "Criterion needs a key, description and positive weight"
            )


@dataclass(frozen=True)
class Rubric:
    version: str
    criteria: tuple[RubricCriterion, ...]

    def __post_init__(self):
        if not self.version or not self.criteria:
            raise DomainError("rubric_invalid", "Rubric needs a version and at least one criterion")
        keys = [c.key for c in self.criteria]
        if len(keys) != len(set(keys)):
            raise DomainError("rubric_invalid", "Rubric criterion keys must be unique")

    def render(self) -> str:
        lines = [f"Rubric version: {self.version}"]
        for criterion in self.criteria:
            lines.append(
                f"- {criterion.key} (weight {criterion.weight:g}): {criterion.description}"
            )
        return "\n".join(lines)


@dataclass(frozen=True)
class RunMetrics:
    """Objective signals captured for one admission."""

    model_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    wall_ms: int = 0
    queue_ms: int = 0
    non_target_changes: int = 0
    contains_estimates: bool = False

    def as_dict(self) -> dict:
        return {
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "wall_ms": self.wall_ms,
            "queue_ms": self.queue_ms,
            "non_target_changes": self.non_target_changes,
            "contains_estimates": self.contains_estimates,
        }


@dataclass(frozen=True)
class JudgeRequest:
    goal: str
    answer: str
    evidence: tuple[str, ...] = ()
    metrics: RunMetrics = field(default_factory=RunMetrics)
    rubric: Rubric | None = None

    def render(self) -> str:
        parts = [f"Goal: {self.goal}", f"Answer:\n{self.answer}"]
        if self.evidence:
            parts.append("Evidence:\n" + "\n".join(f"- {item}" for item in self.evidence))
        parts.append("Metrics:\n" + "\n".join(
            f"- {key}: {value}" for key, value in sorted(self.metrics.as_dict().items())
        ))
        if self.rubric is not None:
            parts.append(self.rubric.render())
        parts.append(
            "Reply with JSON: {\"verdict\": \"pass|fail|uncertain\", "
            "\"scores\": {criterion: 0-1}, \"rationale\": \"...\"}"
        )
        return "\n\n".join(parts)


@dataclass(frozen=True)
class JudgeResult:
    verdict: Verdict
    scores: dict[str, float] = field(default_factory=dict)
    rationale: str = ""
    rubric_version: str = ""
    prompt_version: str = ""

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "scores": dict(self.scores),
            "rationale": self.rationale,
            "rubric_version": self.rubric_version,
            "prompt_version": self.prompt_version,
        }


def weighted_score(result: JudgeResult, rubric: Rubric) -> float:
    """Compute a 0-1 score; missing criteria count as zero (conservative)."""
    total_weight = sum(c.weight for c in rubric.criteria)
    if total_weight <= 0:
        return 0.0
    earned = sum(
        c.weight * max(0.0, min(1.0, result.scores.get(c.key, 0.0)))
        for c in rubric.criteria
    )
    return earned / total_weight
