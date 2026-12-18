"""AutoHarness: bounded, human-gated self-improvement. No live config is edited."""

import pytest

from deep_harness.application.autoharness import (
    AutoHarnessService,
    InMemoryAuditLog,
    InMemoryPatchSink,
)
from deep_harness.domain.autoharness import (
    ALLOWED_KEYS,
    Adjustment,
    FailurePattern,
    Proposal,
    detect_patterns,
    propose,
)
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.domain.telemetry import (
    ATTR_FINISH_REASONS,
    ATTR_OPERATION,
    ATTR_TOOL_NAME,
    Span,
    Trace,
)


def _tool_trace(trace_id, *, error=False, code="timeout", tool="terminal"):
    tool_span = Span(
        span_id=fingerprint((trace_id, "tool"))[:16],
        name=f"execute_tool {tool}",
        kind="execute_tool",
        status="error" if error else "ok",
        attributes={
            ATTR_OPERATION: "execute_tool",
            ATTR_TOOL_NAME: tool,
            "error_code": code,
        },
    )
    return Trace(
        trace_id=trace_id,
        session_id="s1",
        admission_id=f"a-{trace_id}",
        spans=(
            Span(
                span_id=fingerprint((trace_id, "root"))[:16],
                name="invoke_agent",
                kind="invoke_agent",
            ),
            tool_span,
        ),
    )


def _context_trace(trace_id, *, long_outputs=1, chat_count=1):
    spans = [
        Span(span_id=fingerprint((trace_id, "root"))[:16], name="invoke_agent", kind="invoke_agent")
    ]
    for i in range(chat_count):
        spans.append(
            Span(
                span_id=fingerprint((trace_id, "chat", i))[:16],
                name="chat",
                kind="chat",
                attributes={ATTR_FINISH_REASONS: ["length"]} if i < long_outputs else {},
            )
        )
    return Trace(
        trace_id=trace_id, session_id="s1", admission_id=f"a-{trace_id}", spans=tuple(spans)
    )


class FakeClock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value


# -- domain: detection -------------------------------------------------------
def test_detect_tool_timeout_only_on_timeout_code():
    trace = _tool_trace("t1", error=True, code="timeout")
    kinds = {item.kind for item in detect_patterns(trace)}
    assert "tool_timeout" in kinds
    assert "tool_failure" not in kinds


def test_detect_generic_failure_requires_half_of_tools():
    one = Trace(
        trace_id="t1",
        session_id="s",
        admission_id="a",
        spans=(
            Span(span_id="root", name="invoke_agent", kind="invoke_agent"),
            Span(span_id="a", name="execute_tool x", kind="execute_tool", status="error",
                 attributes={ATTR_TOOL_NAME: "x", "error_code": "denied"}),
            Span(span_id="b", name="execute_tool y", kind="execute_tool", status="ok",
                 attributes={ATTR_TOOL_NAME: "y"}),
            Span(span_id="c", name="execute_tool z", kind="execute_tool", status="ok",
                 attributes={ATTR_TOOL_NAME: "z"}),
        ),
    )
    assert detect_patterns(one) == []


def test_detect_context_pressure_on_length_finish():
    kinds = {item.kind for item in detect_patterns(_context_trace("t1"))}
    assert "context_pressure" in kinds


def test_detect_budget_pressure_on_many_chat_spans():
    trace = _context_trace("t1", chat_count=13, long_outputs=0)
    kinds = {item.kind for item in detect_patterns(trace)}
    assert "budget_pressure" in kinds


# -- domain: bounded proposals ----------------------------------------------
def test_proposal_requires_minimum_evidence():
    traces = [_tool_trace("t1", error=True)]
    batch = propose(
        traces, current={"execution.tool_execution_timeout_seconds": 150}, min_evidence=2
    )
    assert batch.proposals == ()
    assert batch.patterns_found >= 1


def test_proposal_is_bounded_by_ratio_and_ceiling():
    traces = [_tool_trace("t1", error=True), _tool_trace("t2", error=True)]
    batch = propose(
        traces,
        current={"execution.tool_execution_timeout_seconds": 100},
        ceilings={"execution.tool_execution_timeout_seconds": 110},
        max_ratio=2.0,
        min_evidence=2,
    )
    assert len(batch.proposals) == 1
    adj = batch.proposals[0].adjustment
    assert adj.proposed == 110  # ceiling wins over 200
    assert adj.key in ALLOWED_KEYS


def test_proposal_is_deterministic():
    traces = [_tool_trace("t1", error=True), _tool_trace("t2", error=True)]
    current = {"execution.tool_execution_timeout_seconds": 150}
    a = propose(traces, current=current, now=1.0, owner="op")
    b = propose(traces, current=current, now=1.0, owner="op")
    assert [p.proposal_id for p in a.proposals] == [p.proposal_id for p in b.proposals]


def test_non_allowlisted_key_never_proposed():
    batch = propose(
        [_context_trace("t1", chat_count=13, long_outputs=0),
         _context_trace("t2", chat_count=13, long_outputs=0)],
        current={"permissions.mode": "ask"},
        min_evidence=2,
    )
    assert all(p.adjustment.key in ALLOWED_KEYS for p in batch.proposals)
    assert all(p.adjustment.key != "permissions.mode" for p in batch.proposals)


def test_proposal_rejects_invalid_ratio():
    with pytest.raises(DomainError):
        propose([], current={}, max_ratio=1.0)


# -- service: approval gate --------------------------------------------------
def _batch():
    traces = [_tool_trace("t1", error=True), _tool_trace("t2", error=True)]
    return propose(
        traces,
        current={"execution.tool_execution_timeout_seconds": 150},
        min_evidence=2,
        owner="operator",
    )


def test_apply_requires_approval():
    service = AutoHarnessService(clock=FakeClock())
    batch = service.observe(
        [_tool_trace("t1", error=True), _tool_trace("t2", error=True)],
        current={"execution.tool_execution_timeout_seconds": 150},
        min_evidence=2,
        owner="operator",
    )
    pid = batch.proposals[0].proposal_id
    with pytest.raises(DomainError) as exc:
        service.apply(pid, token="fake", owner="operator")
    assert exc.value.code == "autoharness_no_approval"


def test_full_happy_path_approve_apply_verify_accept():
    clock = FakeClock()
    sink = InMemoryPatchSink()
    audit = InMemoryAuditLog()
    service = AutoHarnessService(sink=sink, audit=audit, clock=clock)
    batch = service.observe(
        [_tool_trace("t1", error=True), _tool_trace("t2", error=True)],
        current={"execution.tool_execution_timeout_seconds": 150},
        min_evidence=2,
        owner="operator",
    )
    pid = batch.proposals[0].proposal_id

    approval = service.approve(pid, owner="operator", ttl_seconds=60)
    assert approval.proposal_id == pid
    outcome = service.apply(pid, token=approval.token, owner="operator")
    assert outcome.status == "applied"
    assert outcome.patch == {"execution.tool_execution_timeout_seconds": pytest.approx(187.5)}
    assert sink.patches[pid] == outcome.patch  # isolated: patch handed to sink

    accepted = service.verify_and_accept(
        pid, owner="operator", verifier=lambda proposal, patch: True
    )
    assert accepted is True
    assert service.status()["proposals"][pid]["stage"] == "accepted"
    events = [item["event"] for item in audit.events]
    assert events == [
        "autoharness.observe", "autoharness.approve", "autoharness.apply",
        "autoharness.verify", "autoharness.accept",
    ]


def test_approval_is_single_use_and_owner_bound():
    service = AutoHarnessService(clock=FakeClock())
    batch = _batch()
    service._proposals = {p.proposal_id: p for p in batch.proposals}
    pid = batch.proposals[0].proposal_id
    approval = service.approve(pid, owner="alice")

    with pytest.raises(DomainError):  # wrong owner
        service.apply(pid, token=approval.token, owner="bob")
    with pytest.raises(DomainError):  # wrong token
        service.apply(pid, token="x" * 32, owner="alice")
    service.apply(pid, token=approval.token, owner="alice")
    with pytest.raises(DomainError) as exc:  # re-apply refused, never retried
        service.apply(pid, token=approval.token, owner="alice")
    assert exc.value.code == "autoharness_applied"


def test_approval_expiry():
    clock = FakeClock()
    service = AutoHarnessService(clock=clock)
    batch = _batch()
    service._proposals = {p.proposal_id: p for p in batch.proposals}
    pid = batch.proposals[0].proposal_id
    approval = service.approve(pid, owner="op", ttl_seconds=10)
    clock.value = 2000.0
    with pytest.raises(DomainError) as exc:
        service.apply(pid, token=approval.token, owner="op")
    assert exc.value.code == "autoharness_expired"


def test_reject_then_approve_blocked():
    service = AutoHarnessService(clock=FakeClock())
    batch = _batch()
    service._proposals = {p.proposal_id: p for p in batch.proposals}
    pid = batch.proposals[0].proposal_id
    service.reject(pid, owner="op", reason="not now")
    with pytest.raises(DomainError):
        service.approve(pid, owner="op")


def test_verify_failure_never_accepts():
    service = AutoHarnessService(clock=FakeClock())
    batch = _batch()
    service._proposals = {p.proposal_id: p for p in batch.proposals}
    pid = batch.proposals[0].proposal_id
    approval = service.approve(pid, owner="op")
    service.apply(pid, token=approval.token, owner="op")
    with pytest.raises(DomainError) as exc:
        service.verify_and_accept(pid, owner="op", verifier=lambda *_: False)
    assert exc.value.code == "autoharness_verify_failed"
    assert service.status()["proposals"][pid]["stage"] == "applied:applied"


def test_verifier_exception_is_contained():
    def boom(*_):
        raise RuntimeError("test harness unavailable")

    service = AutoHarnessService(clock=FakeClock())
    batch = _batch()
    service._proposals = {p.proposal_id: p for p in batch.proposals}
    pid = batch.proposals[0].proposal_id
    approval = service.approve(pid, owner="op")
    service.apply(pid, token=approval.token, owner="op")
    with pytest.raises(DomainError):
        service.verify_and_accept(pid, owner="op", verifier=boom)


# -- service: unknown outcome never retried ---------------------------------
class UnknownSink(InMemoryPatchSink):
    def apply(self, proposal_id, patch):
        return "unknown"


def test_unknown_outcome_frozen_until_reconciled():
    service = AutoHarnessService(sink=UnknownSink(), clock=FakeClock())
    batch = _batch()
    service._proposals = {p.proposal_id: p for p in batch.proposals}
    pid = batch.proposals[0].proposal_id
    approval = service.approve(pid, owner="op")
    outcome = service.apply(pid, token=approval.token, owner="op")
    assert outcome.status == "unknown"
    with pytest.raises(DomainError) as exc:
        service.apply(pid, token=approval.token, owner="op")
    assert exc.value.code == "autoharness_applied"  # never auto-retried
    with pytest.raises(DomainError):
        service.verify_and_accept(pid, owner="op", verifier=lambda *_: True)
    reconciled = service.reconcile_unknown(pid, owner="op", confirmed=True)
    assert reconciled.status == "applied"
    assert service.verify_and_accept(pid, owner="op", verifier=lambda *_: True) is True


def test_unconfirmed_reconcile_discards_apply():
    service = AutoHarnessService(sink=UnknownSink(), clock=FakeClock())
    batch = _batch()
    service._proposals = {p.proposal_id: p for p in batch.proposals}
    pid = batch.proposals[0].proposal_id
    approval = service.approve(pid, owner="op")
    service.apply(pid, token=approval.token, owner="op")
    with pytest.raises(DomainError):
        service.reconcile_unknown(pid, owner="op", confirmed=False)
    assert service.status()["proposals"][pid]["stage"] == "proposed"


def test_owner_required_everywhere():
    service = AutoHarnessService(clock=FakeClock())
    batch = _batch()
    service._proposals = {p.proposal_id: p for p in batch.proposals}
    pid = batch.proposals[0].proposal_id
    with pytest.raises(DomainError):
        service.approve(pid, owner="")
    service.approve(pid, owner="op")
    with pytest.raises(DomainError):
        service.reject(pid, owner="")


def test_proposals_are_inert_data_only():
    """Proposal/adjustment types are plain dataclasses with no side effects."""
    batch = _batch()
    proposal = batch.proposals[0]
    assert isinstance(proposal, Proposal)
    assert isinstance(proposal.adjustment, Adjustment)
    assert isinstance(proposal.evidence[0], FailurePattern)
    assert set(proposal.as_dict()) >= {
        "proposal_id", "pattern", "adjustment", "evidence", "owner"
    }
