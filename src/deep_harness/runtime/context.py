"""Unified context projection facade (kernel-v3) over persisted heads.

Compression never edits persisted messages. L0/X1/L2 are pure request-time
transformations; L3 (whole-turn archive) and L4 (reset) persist a new head,
archive rows, compaction audit rows and events in one transaction guarded by
the admission claim and optimistic head revision.
"""

from __future__ import annotations

import json
from time import time

from sqlalchemy import insert, select, update

from deep_harness.domain.context_policy import (
    KERNEL_VERSION,
    ContextPolicy,
    HeadView,
    ProjectedContext,
    ProjectionPlan,
    canonical_json,
    normalize_summary,
)
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.infrastructure import schema as s
from deep_harness.runtime.context_kernel import (
    ObservationIndex,
    ProjectionEngine,
    SummaryV2Builder,
    TokenAccountant,
)
from deep_harness.server_config import number


def serialized_size(messages, *, utf8=False):
    value = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
    return len(value.encode("utf-8")) if utf8 else len(value)


class ContextProjector:
    """The single kernel-v3 projector shared by Standard and Deep runtimes."""

    def __init__(
        self,
        store,
        executions,
        limits=None,
        *,
        policy: ContextPolicy | None = None,
        model=None,
        session=None,
        window_tokens: int | None = None,
        output_reserve_tokens: int | None = None,
    ):
        self.store = store
        self.executions = executions
        self.limits = limits
        self.policy = policy or ContextPolicy()
        self.model = model
        self.session = session
        self.window_tokens = window_tokens
        self.output_reserve_tokens = output_reserve_tokens
        self.accountant = TokenAccountant(self.policy, model=self._model_name())
        self.engine = ProjectionEngine(self.policy, self.accountant, model_name=self._model_name())
        self.summaries = SummaryV2Builder(self.policy)
        self.last_plan: ProjectionPlan | None = None
        self.last_projected: ProjectedContext | None = None
        self._observed_levels: dict[str, str] = {}

    def _model_name(self) -> str | None:
        identity = getattr(self.model, "identity", None)
        if isinstance(identity, dict):
            for key in ("name", "model"):
                if isinstance(identity.get(key), str):
                    return identity[key]
        for key in ("model", "name"):
            value = getattr(self.model, key, None)
            if isinstance(value, str):
                return value
        return None

    def _window(self) -> int:
        if self.window_tokens:
            return int(self.window_tokens)
        identity = getattr(self.model, "identity", None)
        if isinstance(identity, dict) and identity.get("context_window_tokens"):
            return int(identity["context_window_tokens"])
        configured = number("model.context_window_tokens")
        return int(configured) if configured else 32768

    def _reserve(self) -> int:
        if self.output_reserve_tokens is not None:
            return int(self.output_reserve_tokens)
        identity = getattr(self.model, "identity", None)
        try:
            reserve = int(number("model.context_output_reserve_tokens"))
        except Exception:
            reserve = 2048
        if isinstance(identity, dict) and identity.get("context_output_reserve_tokens"):
            reserve = int(identity["context_output_reserve_tokens"])
        # Finalization now uses the model-level output cap (same reserve), so
        # there is no separate, larger closing-call reservation anymore.
        return reserve

    async def _read_head(self, session_id: str) -> HeadView:
        if not hasattr(self.store, "engine"):
            return HeadView()
        async with self.store.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(s.context_heads).where(s.context_heads.c.session_id == session_id)
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return HeadView()
        policy_version = row.get("policy_version") or KERNEL_VERSION
        if policy_version != KERNEL_VERSION:
            raise DomainError(
                "context_integrity_failed",
                f"Unsupported context policy version: {policy_version}",
            )
        summary_json = row.get("summary_json")
        return HeadView(
            dropped_ids=frozenset(row.get("dropped_ids") or ()),
            revision=int(row.get("revision") or 0),
            summary=row.get("summary") or "",
            summary_json=normalize_summary(summary_json) if summary_json else None,
            policy_version=policy_version,
        )

    async def project(
        self,
        claim,
        prompt,
        tools,
        messages,
        *,
        max_context_bytes=None,
        continuation=None,
        pinned_blocks=(),
        force=None,
        reason="",
        max_tokens_override=None,
        summary_extra=None,
    ):
        session_id = claim.admission.session_id
        head = await self._read_head(session_id)
        tool_list = list(tools or [])
        prompt_text = prompt or ""
        tools_json = canonical_json(tool_list)
        prompt_detail = self.accountant.count_text_detail(prompt_text)
        tools_detail = self.accountant.count_text_detail(tools_json)
        blocks = list(pinned_blocks)
        if not blocks and hasattr(self.store, "engine"):
            try:
                observation = ObservationIndex.from_messages(messages)
                blocks = observation.pinned_blocks(
                    max_tokens=min(300, self.policy.pinned_facts_max_tokens // 3)
                )
            except Exception:
                blocks = []
        plan = self.engine.plan(
            prompt=prompt_text,
            tools=tool_list,
            messages=messages,
            head=head,
            prompt_tokens=prompt_detail["tokens"],
            tools_tokens=tools_detail["tokens"],
            prompt_chars=len(prompt_text),
            tools_chars=len(tools_json),
            prompt_bytes=len(prompt_text.encode("utf-8")),
            tools_bytes=len(tools_json.encode("utf-8")),
            pinned_blocks=blocks,
            continuation=continuation,
            window_tokens=self._window(),
            output_reserve_tokens=self._reserve(),
            max_context_bytes=max_context_bytes,
            max_tokens_override=max_tokens_override,
            force=force,
            reason=reason,
            summary_extra=summary_extra,
        )
        if plan.integrity_missing:
            raise DomainError(
                "context_integrity_failed", "missing: " + ", ".join(plan.integrity_missing)
            )
        if plan.exhausted:
            raise DomainError(
                "context_budget_exhausted",
                "Prompt, tools and observable history exceed the context budget; "
                "use smaller reads or start a new session",
            )
        if plan.requires_commit:
            await self._persist(claim, plan)
        elif plan.level in {"L1", "L2"}:
            previous = self._observed_levels.get(claim.admission.id)
            if previous != plan.level:
                self._observed_levels[claim.admission.id] = plan.level
                await self._emit_observation(claim, plan)
        self.last_plan = plan
        prefix_fingerprint = fingerprint({"prompt": prompt_text, "tools": tool_list})
        projected = ProjectedContext(
            prompt=prompt_text,
            tools=tool_list,
            messages=plan.projected,
            digest=fingerprint(
                {"prompt": prompt_text, "tools": tool_list, "messages": plan.projected}
            ),
            usage=plan.usage,
            level=plan.level,
            applied_ops=plan.applied_ops,
            prefix_fingerprint=prefix_fingerprint,
            dynamic_fingerprint=plan.dynamic_fingerprint,
            archived_ids=tuple(message.get("id", "") for message in plan.archived),
            summary=plan.summary_json,
            requires_commit=plan.requires_commit,
            revision=plan.revision if plan.requires_commit else plan.expected_revision,
        )
        self.last_projected = projected
        return plan.projected

    async def project_context(
        self,
        claim,
        prompt,
        tools,
        messages,
        *,
        max_context_bytes=None,
        continuation=None,
        pinned_blocks=(),
        force=None,
        reason="",
        max_tokens_override=None,
        summary_extra=None,
    ) -> ProjectedContext:
        await self.project(
            claim,
            prompt,
            tools,
            messages,
            max_context_bytes=max_context_bytes,
            continuation=continuation,
            pinned_blocks=pinned_blocks,
            force=force,
            reason=reason,
            max_tokens_override=max_tokens_override,
            summary_extra=summary_extra,
        )
        assert self.last_projected is not None
        return self.last_projected

    async def _persist(self, claim, plan: ProjectionPlan) -> None:
        session_id = claim.admission.session_id
        if not hasattr(self.store, "transaction"):
            return
        raise_on_conflict = True
        async with self.store.transaction() as conn:
            if getattr(claim, "assertable", True) and hasattr(self.executions, "assert_claim"):
                await self.executions.assert_claim(conn, claim)
            existing = (
                (
                    await conn.execute(
                        select(s.context_heads).where(s.context_heads.c.session_id == session_id)
                    )
                )
                .mappings()
                .first()
            )
            values = {
                "revision": plan.revision,
                "dropped_ids": sorted(plan.dropped_ids),
                "summary": plan.summary_text,
                "summary_version": 2,
                "policy_version": KERNEL_VERSION,
                "compaction_level": plan.level,
                "summary_json": plan.summary_json,
                "summary_digest": plan.summary_digest,
                "facts_digest": plan.facts_digest,
                "updated_at": time(),
            }
            if existing is not None:
                if int(existing["revision"]) != plan.expected_revision and raise_on_conflict:
                    raise DomainError(
                        "context_conflict", "Context revision changed during compaction"
                    )
                result = await conn.execute(
                    update(s.context_heads)
                    .where(
                        s.context_heads.c.session_id == session_id,
                        s.context_heads.c.revision == plan.expected_revision,
                    )
                    .values(**values)
                )
                if result.rowcount != 1 and raise_on_conflict:
                    raise DomainError(
                        "context_conflict", "Context revision changed during compaction"
                    )
            else:
                if plan.expected_revision != 0 and raise_on_conflict:
                    raise DomainError(
                        "context_conflict", "Context revision changed during compaction"
                    )
                await conn.execute(insert(s.context_heads).values(session_id=session_id, **values))
            if plan.archived:
                await conn.execute(
                    insert(s.context_archives).values(
                        id=fingerprint({"session": session_id, "revision": plan.revision}),
                        session_id=session_id,
                        revision=plan.revision,
                        messages=list(plan.archived),
                        summary=plan.summary_text,
                    )
                )
            await conn.execute(
                insert(s.context_compactions).values(
                    id=fingerprint(
                        {"session": session_id, "revision": plan.revision, "kind": "compaction"}
                    ),
                    session_id=session_id,
                    revision=plan.revision,
                    admission_id=claim.admission.id,
                    level=plan.level,
                    reason=plan.reason or "compact_ratio",
                    policy_version=KERNEL_VERSION,
                    tokens_before=int(plan.tokens_before or 0),
                    tokens_after=plan.usage.projected_total_tokens,
                    estimated=1 if plan.usage.estimated else 0,
                    archived_messages=len(plan.archived),
                    summary_digest=plan.summary_digest or None,
                    facts_digest=plan.facts_digest or None,
                    summary_json=plan.summary_json,
                    created_at=time(),
                )
            )
            payload = {
                "revision": plan.revision,
                "level": plan.level,
                "reason": plan.reason
                or ("operator_reset" if plan.level == "L4" else "compact_ratio"),
                "persisted": True,
                "policy_version": KERNEL_VERSION,
                "tokens_before": int(plan.tokens_before or 0),
                "tokens_after": plan.usage.projected_total_tokens,
                "estimated": plan.usage.estimated,
                "archived_messages": len(plan.archived),
                "summary_version": 2,
                "summary_digest": plan.summary_digest,
                "facts_digest": plan.facts_digest,
                "admission_id": claim.admission.id,
            }
            await self.store.append_event(conn, session_id, "context.compacted", payload)
            if plan.level == "L4":
                await self.store.append_event(
                    conn,
                    session_id,
                    "context.reset",
                    {
                        "revision": plan.revision,
                        "mode": "reset",
                        "package_digest": plan.facts_digest,
                        "reason": plan.reason or "operator_reset",
                    },
                )

    async def _emit_observation(self, claim, plan: ProjectionPlan) -> None:
        if not hasattr(self.store, "transaction"):
            return
        try:
            async with self.store.transaction() as conn:
                if getattr(claim, "assertable", True) and hasattr(self.executions, "assert_claim"):
                    await self.executions.assert_claim(conn, claim)
                await self.store.append_event(
                    conn,
                    claim.admission.session_id,
                    "context.compacted",
                    {
                        "revision": plan.expected_revision,
                        "level": plan.level,
                        "reason": plan.reason or "soft_ratio",
                        "persisted": False,
                        "policy_version": KERNEL_VERSION,
                        "tokens_after": plan.usage.projected_total_tokens,
                        "estimated": plan.usage.estimated,
                        "archived_messages": 0,
                        "admission_id": claim.admission.id,
                    },
                )
        except DomainError:
            raise
        except Exception:
            pass

    async def commit_reset(
        self,
        claim,
        package=None,
        mode: str = "reset",
        *,
        prompt: str | None = None,
        tools=None,
        messages: list[dict] | None = None,
        reason: str | None = None,
        max_context_bytes: int | None = None,
    ) -> ProjectionPlan:
        session_id = claim.admission.session_id
        if prompt is None or tools is None or messages is None:
            if self.session is None:
                raise DomainError("context_operation_invalid", "Reset requires the session context")
            prompt = prompt if prompt is not None else self.session.prompt
            tools = tools if tools is not None else self.session.tools
            messages = await self.store.history(session_id)
        if mode not in {"soft", "reset"}:
            raise DomainError("context_operation_invalid", "Compact mode must be soft or reset")
        force = "reset" if mode == "reset" else "soft"
        await self.project(
            claim,
            prompt,
            tools,
            messages,
            max_context_bytes=max_context_bytes,
            continuation=package,
            force=force,
            reason=reason or ("operator_reset" if mode == "reset" else "operator_soft"),
        )
        assert self.last_plan is not None
        return self.last_plan

    async def build_snapshot(self, claim) -> dict:
        head = await self._read_head(claim.admission.session_id)
        return {
            "policy_version": head.policy_version,
            "revision": head.revision,
            "summary": head.summary,
            "summary_json": head.summary_json,
            "dropped_ids": sorted(head.dropped_ids),
            "level": self.last_plan.level if self.last_plan else "L0",
        }


async def record_projection(
    store,
    executions,
    runtime_state,
    claim,
    projected: ProjectedContext,
    *,
    caused_by: str = "unknown",
) -> None:
    """Update RuntimeState from a projection and emit context.prefix on change."""
    changed = runtime_state.observe_prefix(projected.prefix_fingerprint, caused_by=caused_by)
    runtime_state.context_revision = int(getattr(projected, "revision", 0) or 0)
    runtime_state.compaction_level = projected.level
    runtime_state.context_tokens = projected.usage.projected_total_tokens
    runtime_state.context_estimated = projected.usage.estimated
    if not changed or not hasattr(store, "transaction"):
        return
    last = runtime_state.prefix_observations[-1] if runtime_state.prefix_observations else {}
    payload = {
        "fingerprint": projected.prefix_fingerprint,
        "previous_fingerprint": last.get("previous_fingerprint", ""),
        "hit": bool(last.get("hit")),
        "invalidation": last.get("invalidation") or caused_by,
        "dynamic_fingerprint": projected.dynamic_fingerprint,
        "admission_id": claim.admission.id,
    }
    try:
        async with store.transaction() as conn:
            if getattr(claim, "assertable", True) and hasattr(executions, "assert_claim"):
                await executions.assert_claim(conn, claim)
            await store.append_event(conn, claim.admission.session_id, "context.prefix", payload)
    except Exception:
        pass
