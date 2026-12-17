"""Application service wiring hook dispatch into the run lifecycle."""

from __future__ import annotations

from deep_harness.domain.hooks import HookContext, HookDecision, HookRegistry
from deep_harness.domain.models import DomainError
from deep_harness.server_config import number, setting


class HookBus:
    """Owns a HookRegistry and exposes fail-closed checks at tool boundaries."""

    def __init__(self, *, enabled: bool | None = None):
        self.registry = HookRegistry(max_handlers=int(number("hooks.max_handlers")))
        self.enabled = bool(setting("hooks.enabled")) if enabled is None else enabled

    def register(self, event, name, handler) -> None:
        self.registry.register(event, name, handler)

    def pre_tool(
        self,
        *,
        tool_name: str,
        session_id: str = "",
        admission_id: str = "",
        arguments: dict | None = None,
    ) -> tuple[HookDecision, list[str]]:
        if not self.enabled:
            return HookDecision.allow(), []
        ctx = HookContext(
            "PreToolUse", tool_name=tool_name, session_id=session_id,
            admission_id=admission_id, payload={"arguments": arguments or {}},
        )
        return self.registry.dispatch(ctx)

    def post_tool(self, *, tool_name: str, result: str, session_id: str = "") -> list[str]:
        if not self.enabled:
            return []
        ctx = HookContext(
            "PostToolUse", tool_name=tool_name, session_id=session_id,
            payload={"result_chars": len(result)},
        )
        decision, annotations = self.registry.dispatch(ctx)
        return annotations

    def on_compact(self, *, session_id: str = "") -> tuple[HookDecision, list[str]]:
        if not self.enabled:
            return HookDecision.allow(), []
        return self.registry.dispatch(HookContext("PreCompact", session_id=session_id))

    def on_stop(self, *, session_id: str = "") -> list[str]:
        if not self.enabled:
            return []
        _, annotations = self.registry.dispatch(HookContext("Stop", session_id=session_id))
        return annotations

    def enforce(self, decision: HookDecision) -> None:
        """Raise a domain refusal when a hook denied the action."""
        if decision.decision == "deny":
            raise DomainError("hook_denied", decision.reason or "Denied by lifecycle hook")
