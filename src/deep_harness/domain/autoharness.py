"""Trace-driven, bounded self-improvement proposals — framework independent.

AutoHarness observes derived traces (already read from the durable event ledger)
and emits *proposals*, never changes. A proposal is inert data: an adjustment to
a whitelisted numeric budget key, bounded in magnitude, backed by evidence spans.

Safety invariants (see AGENTS.md):
- Observation is read-only; nothing here mutates execution or config.
- Only an explicit allowlist of budget keys may be adjusted; no code, prompts,
  permission modes or tool grants are ever proposed.
- Every adjustment is bounded by a ratio and an absolute ceiling.
- A proposal is not applied here. Applying requires a separate, human-approved
  step in the application layer (``AutoHarnessService``).
- Provenance (trace/span ids) and a deterministic fingerprint make each proposal
  auditable and replay-stable.

This module imports no framework and reads no live configuration.
"""

from dataclasses import dataclass
from typing import Literal

from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.domain.telemetry import (
    ATTR_FINISH_REASONS,
    ATTR_TOOL_NAME,
    Trace,
)

FailureKind = Literal[
    "tool_timeout", "tool_failure", "budget_pressure", "context_pressure"
]

# The only keys AutoHarness is ever allowed to adjust. These are numeric budgets
# whose increase is safe and reversible; nothing touches permissions, prompts,
# model selection, code or tool grants.
ALLOWED_KEYS = frozenset(
    {
        "execution.max_model_calls",
        "execution.max_tool_calls",
        "execution.max_run_tokens",
        "execution.max_context_characters",
        "execution.summary_characters",
        "execution.tool_execution_timeout_seconds",
        "execution.wall_seconds",
    }
)

# Per-key caps. ``max_ratio`` bounds the multiplicative step from the current
# value (proposed <= current * max_ratio); ``ceiling`` is an absolute hard stop
# sourced from configuration. The stricter of the two always wins.
DEFAULT_MAX_RATIO = 1.25


@dataclass(frozen=True)
class FailurePattern:
    """One observed failure signal, tied to concrete span evidence."""

    kind: FailureKind
    trace_id: str
    session_id: str
    admission_id: str
    span_id: str
    # Metadata only — a tool name or error code, never prompt/tool content.
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "trace_id": self.trace_id,
            "session_id": self.session_id,
            "admission_id": self.admission_id,
            "span_id": self.span_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class Adjustment:
    """A single bounded numeric budget change."""

    key: str
    current: float
    proposed: float
    rationale: str

    def as_dict(self) -> dict:
        return {
            "key": self.key,
            "current": self.current,
            "proposed": self.proposed,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class Proposal:
    """An inert, auditable improvement proposal awaiting human approval."""

    proposal_id: str
    pattern: FailureKind
    adjustment: Adjustment
    evidence: tuple[FailurePattern, ...] = ()
    created_at: float = 0.0
    owner: str = ""

    def as_dict(self) -> dict:
        return {
            "proposal_id": self.proposal_id,
            "pattern": self.pattern,
            "adjustment": self.adjustment.as_dict(),
            "evidence": [item.as_dict() for item in self.evidence],
            "created_at": self.created_at,
            "owner": self.owner,
        }


@dataclass(frozen=True)
class ProposalBatch:
    """A deterministic set of proposals derived from a set of traces."""

    proposals: tuple[Proposal, ...] = ()
    traces_observed: int = 0
    patterns_found: int = 0

    def as_dict(self) -> dict:
        return {
            "proposals": [item.as_dict() for item in self.proposals],
            "traces_observed": self.traces_observed,
            "patterns_found": self.patterns_found,
        }


# Map an observed failure kind to the budget key it may safely relax.
_PATTERN_TO_KEY = {
    "tool_timeout": "execution.tool_execution_timeout_seconds",
    "tool_failure": "execution.max_tool_calls",
    "budget_pressure": "execution.max_model_calls",
    "context_pressure": "execution.max_context_characters",
}

_PATTERN_RATIONALE = {
    "tool_timeout": "工具超时集中出现，适度放宽单次工具等待上限",
    "tool_failure": "工具失败占比偏高，适度放宽单轮工具预算以便完成恢复",
    "budget_pressure": "模型调用频繁触及预算，适度放宽单轮调用上限",
    "context_pressure": "输出因长度被截断，适度放宽上下文预算",
}


def _context(trace: Trace) -> tuple[str, str, str]:
    return trace.trace_id, trace.session_id, trace.admission_id


def detect_patterns(trace: Trace) -> list[FailurePattern]:
    """Extract failure signals from a derived trace. Pure and read-only.

    Only span metadata (status, error_code, finish_reasons) is inspected — never
    prompt or tool content. At most one pattern per kind is emitted per trace to
    keep evidence bounded.
    """
    found: dict[FailureKind, FailurePattern] = {}
    trace_id, session_id, admission_id = _context(trace)
    tool_total = 0
    tool_errors = 0
    timeout_evidence: FailurePattern | None = None
    generic_evidence: FailurePattern | None = None

    for span in trace.spans:
        if span.kind == "execute_tool":
            tool_total += 1
            if span.status != "error":
                continue
            tool_errors += 1
            attrs = span.attributes or {}
            code = str(attrs.get("error_code", "unknown"))
            name = str(attrs.get(ATTR_TOOL_NAME, "unknown"))
            pattern = FailurePattern(
                kind="tool_timeout",
                trace_id=trace_id,
                session_id=session_id,
                admission_id=admission_id,
                span_id=span.span_id,
                detail=f"{name}:{code}",
            )
            if "timeout" in code.lower() and timeout_evidence is None:
                timeout_evidence = pattern
            elif generic_evidence is None:
                generic_evidence = FailurePattern(
                    kind="tool_failure",
                    trace_id=trace_id,
                    session_id=session_id,
                    admission_id=admission_id,
                    span_id=span.span_id,
                    detail=f"{name}:{code}",
                )

    if timeout_evidence is not None:
        found["tool_timeout"] = timeout_evidence
    elif tool_total and tool_errors / tool_total >= 0.5 and generic_evidence is not None:
        found["tool_failure"] = generic_evidence

    chat_spans = [span for span in trace.spans if span.kind == "chat"]
    long_outputs = 0
    for span in chat_spans:
        reasons = (span.attributes or {}).get(ATTR_FINISH_REASONS) or ()
        if any(str(reason) == "length" for reason in reasons):
            long_outputs += 1
    if long_outputs:
        first = chat_spans[0]
        found["context_pressure"] = FailurePattern(
            kind="context_pressure",
            trace_id=trace_id,
            session_id=session_id,
            admission_id=admission_id,
            span_id=first.span_id,
            detail=f"length_finish={long_outputs}",
        )
    # A very high model-call count within one admission is a budget-pressure
    # signal on its own (each chat span is one model call in the derived tree).
    if len(chat_spans) >= 12:
        first = chat_spans[0]
        found.setdefault(
            "budget_pressure",
            FailurePattern(
                kind="budget_pressure",
                trace_id=trace_id,
                session_id=session_id,
                admission_id=admission_id,
                span_id=first.span_id,
                detail=f"model_calls={len(chat_spans)}",
            ),
        )
    return list(found.values())


def _bounded_proposed(
    key: str,
    current: float,
    *,
    max_ratio: float,
    ceiling: float,
) -> float | None:
    """Compute a bounded increase; return None when no safe step is possible."""
    if key not in ALLOWED_KEYS:
        raise DomainError("autoharness_key_denied", "Config key is not adjustable")
    if current <= 0:
        return None
    target = current * max_ratio
    if ceiling > 0:
        target = min(target, ceiling)
    if target <= current:
        return None
    return target


def propose(
    traces: list[Trace],
    *,
    current: dict[str, float],
    ceilings: dict[str, float] | None = None,
    max_ratio: float = DEFAULT_MAX_RATIO,
    min_evidence: int = 2,
    max_proposals: int = 3,
    now: float = 0.0,
    owner: str = "",
) -> ProposalBatch:
    """Derive bounded proposals from traces. Pure; emits data only.

    Args:
        current: current numeric values for allowlisted keys.
        ceilings: absolute caps per key; keys absent use no cap (ratio only).
        max_ratio: multiplicative bound on each adjustment (> 1).
        min_evidence: distinct traces required before a pattern is proposed.
        max_proposals: cap on returned proposals (cost/signal bound).
        now/owner: provenance carried into the proposal fingerprint.

    A pattern is proposed only when it appears in at least ``min_evidence``
    distinct traces, so a single flaky run cannot trigger a change.
    """
    if max_ratio <= 1:
        raise DomainError("autoharness_ratio", "max_ratio must be greater than 1")
    if min_evidence < 1 or max_proposals < 0:
        raise DomainError("autoharness_bounds", "Invalid evidence or proposal bounds")

    ceilings = ceilings or {}
    by_kind: dict[FailureKind, list[FailurePattern]] = {}
    for trace in traces:
        seen: set[FailureKind] = set()
        for pattern in detect_patterns(trace):
            if pattern.kind in seen:
                continue
            seen.add(pattern.kind)
            by_kind.setdefault(pattern.kind, []).append(pattern)

    proposals: list[Proposal] = []
    for kind, evidence in by_kind.items():
        if len(evidence) < min_evidence:
            continue
        key = _PATTERN_TO_KEY[kind]
        if key not in current:
            continue
        target = _bounded_proposed(
            key,
            float(current[key]),
            max_ratio=max_ratio,
            ceiling=float(ceilings.get(key, 0)),
        )
        if target is None:
            continue
        adjustment = Adjustment(
            key=key,
            current=float(current[key]),
            proposed=target,
            rationale=_PATTERN_RATIONALE[kind],
        )
        unique_evidence = tuple(
            {item.trace_id: item for item in evidence}.values()
        )
        seed = {
            "pattern": kind,
            "adjustment": adjustment.as_dict(),
            "evidence": [item.as_dict() for item in unique_evidence],
            "owner": owner,
            "created_at": now,
        }
        proposals.append(
            Proposal(
                proposal_id=fingerprint(seed)[:32],
                pattern=kind,
                adjustment=adjustment,
                evidence=unique_evidence,
                created_at=now,
                owner=owner,
            )
        )
        if len(proposals) >= max_proposals:
            break

    return ProposalBatch(
        proposals=tuple(sorted(proposals, key=lambda item: item.proposal_id)),
        traces_observed=len(traces),
        patterns_found=sum(len(items) for items in by_kind.values()),
    )
