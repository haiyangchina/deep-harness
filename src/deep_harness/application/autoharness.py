"""AutoHarness orchestration: approve → apply (isolated) → verify → accept.

This service turns inert domain proposals into a controlled, auditable flow.
It never edits live configuration itself: ``apply`` hands a *patch* to a sink
port and records the outcome. Confidence about that outcome is explicit — an
unknown result is frozen and must be reconciled by a human, never retried.

Guardrails enforced here:
- A proposal must still be known, un-rejected and un-applied.
- Approval is explicit, bound to an owner, expiring and single-use.
- Apply requires a valid, unused approval token from the same owner.
- An unknown apply outcome can never be auto-retried; it needs reconciliation.
- Accept requires a successful verifier callback — proposal alone is not proof.
- Every transition is appended to an audit port with a stable fingerprint.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from deep_harness.domain.autoharness import Proposal, ProposalBatch, propose
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.domain.telemetry import Trace

ApplyStatus = Literal["applied", "unknown"]


@dataclass(frozen=True)
class Approval:
    proposal_id: str
    owner: str
    expires_at: float
    token: str


@dataclass(frozen=True)
class ApplyOutcome:
    proposal_id: str
    patch: dict
    status: ApplyStatus
    owner: str
    outcome_id: str


class PatchSink:
    """Port that receives an approved patch. Implementations must be explicit
    about whether the write is confirmed or unknown."""

    def apply(self, proposal_id: str, patch: dict) -> ApplyStatus:  # pragma: no cover
        raise NotImplementedError

    def reconcile(self, proposal_id: str, confirmed: bool) -> None:  # pragma: no cover
        raise NotImplementedError


class InMemoryPatchSink(PatchSink):
    """Test/default sink that records patches without touching any config."""

    def __init__(self):
        self.patches: dict[str, dict] = {}
        self.statuses: dict[str, ApplyStatus] = {}

    def apply(self, proposal_id: str, patch: dict) -> ApplyStatus:
        self.patches[proposal_id] = dict(patch)
        self.statuses[proposal_id] = "applied"
        return "applied"

    def reconcile(self, proposal_id: str, confirmed: bool) -> None:
        self.statuses[proposal_id] = "applied" if confirmed else "unknown"


class AuditLog:
    """Port for appending immutable audit records."""

    def record(self, event: dict) -> None:  # pragma: no cover
        raise NotImplementedError


class InMemoryAuditLog(AuditLog):
    def __init__(self):
        self.events: list[dict] = []

    def record(self, event: dict) -> None:
        self.events.append(dict(event))


@dataclass
class AutoHarnessService:
    """Human-gated self-improvement controller. All state is owned here."""

    sink: PatchSink = field(default_factory=InMemoryPatchSink)
    audit: AuditLog = field(default_factory=InMemoryAuditLog)
    clock: Callable[[], float] = time.time

    def __post_init__(self):
        self._proposals: dict[str, Proposal] = {}
        self._approvals: dict[str, Approval] = {}
        self._rejected: set[str] = set()
        self._outcomes: dict[str, ApplyOutcome] = {}
        self._accepted: set[str] = set()

    # -- observation ---------------------------------------------------------
    def observe(
        self,
        traces: list[Trace],
        *,
        current: dict[str, float],
        ceilings: dict[str, float] | None = None,
        max_ratio: float = 1.25,
        min_evidence: int = 2,
        max_proposals: int = 3,
        owner: str = "",
    ) -> ProposalBatch:
        """Derive proposals and remember them for the approval flow."""
        batch = propose(
            traces,
            current=current,
            ceilings=ceilings,
            max_ratio=max_ratio,
            min_evidence=min_evidence,
            max_proposals=max_proposals,
            now=self.clock(),
            owner=owner,
        )
        for item in batch.proposals:
            self._proposals[item.proposal_id] = item
        self.audit.record(
            {
                "event": "autoharness.observe",
                "owner": owner,
                "traces_observed": batch.traces_observed,
                "patterns_found": batch.patterns_found,
                "proposal_ids": [item.proposal_id for item in batch.proposals],
                "at": self.clock(),
            }
        )
        return batch

    def get(self, proposal_id: str) -> Proposal:
        try:
            return self._proposals[proposal_id]
        except KeyError as exc:
            raise DomainError("autoharness_unknown", "Unknown proposal") from exc

    # -- approval ------------------------------------------------------------
    def approve(
        self, proposal_id: str, *, owner: str, ttl_seconds: float = 600
    ) -> Approval:
        """Issue a single-use approval token bound to proposal and owner."""
        self.get(proposal_id)
        if not owner:
            raise DomainError("autoharness_owner", "An explicit owner is required")
        if proposal_id in self._rejected:
            raise DomainError("autoharness_rejected", "Proposal was rejected")
        if proposal_id in self._approvals:
            raise DomainError("autoharness_approved", "Proposal already approved")
        if proposal_id in self._outcomes:
            raise DomainError("autoharness_applied", "Proposal already applied")
        if ttl_seconds <= 0:
            raise DomainError("autoharness_ttl", "Approval TTL must be positive")
        now = self.clock()
        token = fingerprint(
            {"proposal": proposal_id, "owner": owner, "expires_at": now + ttl_seconds}
        )[:32]
        approval = Approval(proposal_id, owner, now + ttl_seconds, token)
        self._approvals[proposal_id] = approval
        self.audit.record(
            {
                "event": "autoharness.approve",
                "proposal_id": proposal_id,
                "owner": owner,
                "expires_at": approval.expires_at,
                "token": token,
                "at": now,
            }
        )
        return approval

    def reject(self, proposal_id: str, *, owner: str, reason: str = "") -> None:
        self.get(proposal_id)
        if not owner:
            raise DomainError("autoharness_owner", "An explicit owner is required")
        if proposal_id in self._outcomes or proposal_id in self._accepted:
            raise DomainError("autoharness_final", "Proposal already resolved")
        self._rejected.add(proposal_id)
        self._approvals.pop(proposal_id, None)
        self.audit.record(
            {
                "event": "autoharness.reject",
                "proposal_id": proposal_id,
                "owner": owner,
                "reason": reason,
                "at": self.clock(),
            }
        )

    # -- apply (isolated) ----------------------------------------------------
    def apply(self, proposal_id: str, *, token: str, owner: str) -> ApplyOutcome:
        """Apply an approved patch via the sink. Never mutates live config here.

        A proposal can be applied at most once. An unknown sink outcome is
        frozen and refused on further apply until explicitly reconciled.
        """
        self.get(proposal_id)
        approval = self._approvals.get(proposal_id)
        if approval is None:
            raise DomainError("autoharness_no_approval", "Proposal is not approved")
        if owner != approval.owner or token != approval.token:
            raise DomainError("autoharness_token", "Approval token or owner mismatch")
        if self.clock() > approval.expires_at:
            raise DomainError("autoharness_expired", "Approval token expired")
        if proposal_id in self._rejected:
            raise DomainError("autoharness_rejected", "Proposal was rejected")
        if proposal_id in self._outcomes:
            # Includes 'unknown': never auto-retry an uncertain write.
            raise DomainError("autoharness_applied", "Proposal already applied")

        proposal = self._proposals[proposal_id]
        patch = {proposal.adjustment.key: proposal.adjustment.proposed}
        status = self.sink.apply(proposal_id, patch)
        if status not in {"applied", "unknown"}:
            raise DomainError("autoharness_sink", "Sink returned an invalid status")
        outcome = ApplyOutcome(
            proposal_id=proposal_id,
            patch=patch,
            status=status,
            owner=owner,
            outcome_id=fingerprint(
                {"proposal": proposal_id, "patch": patch, "status": status, "at": self.clock()}
            )[:32],
        )
        self._outcomes[proposal_id] = outcome
        self.audit.record(
            {
                "event": "autoharness.apply",
                "proposal_id": proposal_id,
                "owner": owner,
                "patch": patch,
                "status": status,
                "outcome_id": outcome.outcome_id,
                "at": self.clock(),
            }
        )
        return outcome

    def reconcile_unknown(
        self, proposal_id: str, *, owner: str, confirmed: bool
    ) -> ApplyOutcome:
        """Resolve an unknown apply outcome explicitly; never automatic."""
        outcome = self._outcomes.get(proposal_id)
        if outcome is None or outcome.status != "unknown":
            raise DomainError("autoharness_no_unknown", "No unknown outcome to reconcile")
        if not owner:
            raise DomainError("autoharness_owner", "An explicit owner is required")
        if not confirmed:
            self._outcomes.pop(proposal_id, None)
            self._approvals.pop(proposal_id, None)
            self.audit.record(
                {
                    "event": "autoharness.reconcile",
                    "proposal_id": proposal_id,
                    "owner": owner,
                    "confirmed": False,
                    "at": self.clock(),
                }
            )
            raise DomainError(
                "autoharness_unconfirmed", "Outcome not confirmed; apply was discarded"
            )
        self.sink.reconcile(proposal_id, confirmed=True)
        updated = ApplyOutcome(
            proposal_id=outcome.proposal_id,
            patch=outcome.patch,
            status="applied",
            owner=owner,
            outcome_id=outcome.outcome_id,
        )
        self._outcomes[proposal_id] = updated
        self.audit.record(
            {
                "event": "autoharness.reconcile",
                "proposal_id": proposal_id,
                "owner": owner,
                "confirmed": True,
                "at": self.clock(),
            }
        )
        return updated

    # -- verification gate ---------------------------------------------------
    def verify_and_accept(
        self,
        proposal_id: str,
        *,
        owner: str,
        verifier: Callable[[Proposal, dict], bool],
    ) -> bool:
        """Accept only after a verifier confirms regression safety.

        ``verifier`` is injected by the operator (e.g. a gate backed by
        ``scripts/run_tests.sh``). A false/raising verifier never accepts, and
        acceptance is idempotent — it is never retried automatically.
        """
        self.get(proposal_id)
        if not owner:
            raise DomainError("autoharness_owner", "An explicit owner is required")
        if proposal_id in self._accepted:
            return True
        outcome = self._outcomes.get(proposal_id)
        if outcome is None or outcome.status != "applied":
            raise DomainError("autoharness_not_applied", "No confirmed apply to verify")
        try:
            passed = bool(verifier(self._proposals[proposal_id], outcome.patch))
        except Exception:
            passed = False
        self.audit.record(
            {
                "event": "autoharness.verify",
                "proposal_id": proposal_id,
                "owner": owner,
                "passed": passed,
                "at": self.clock(),
            }
        )
        if not passed:
            raise DomainError("autoharness_verify_failed", "Regression verification failed")
        self._accepted.add(proposal_id)
        self.audit.record(
            {
                "event": "autoharness.accept",
                "proposal_id": proposal_id,
                "owner": owner,
                "outcome_id": outcome.outcome_id,
                "at": self.clock(),
            }
        )
        return True

    # -- inspection ----------------------------------------------------------
    def status(self) -> dict:
        def stage(proposal_id: str) -> str:
            if proposal_id in self._accepted:
                return "accepted"
            outcome = self._outcomes.get(proposal_id)
            if outcome is not None:
                return f"applied:{outcome.status}"
            if proposal_id in self._rejected:
                return "rejected"
            if proposal_id in self._approvals:
                return "approved"
            return "proposed"

        return {
            "proposals": {
                pid: {
                    "stage": stage(pid),
                    "proposal": self._proposals[pid].as_dict(),
                }
                for pid in self._proposals
            }
        }
