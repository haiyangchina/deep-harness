"""Lifecycle hook contracts, independent of any framework.

A hook observes a fixed event at a tool/model boundary and may advise the
runtime to allow, deny, or annotate the action. Handlers are operator-defined
and deterministic; this module never executes their content. Decisions are
data so the runtime stays auditable and hooks cannot silently mutate state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

HookEvent = Literal[
    "PreToolUse",
    "PostToolUse",
    "PreModel",
    "PostModel",
    "PreCompact",
    "Stop",
]

HOOK_EVENTS: tuple[HookEvent, ...] = (
    "PreToolUse", "PostToolUse", "PreModel", "PostModel", "PreCompact", "Stop",
)
DECISIONS = ("allow", "deny", "annotate")


@dataclass(frozen=True)
class HookContext:
    event: HookEvent
    tool_name: str = ""
    session_id: str = ""
    admission_id: str = ""
    payload: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "event": self.event,
            "tool_name": self.tool_name,
            "session_id": self.session_id,
            "admission_id": self.admission_id,
            "payload": self.payload,
        }


@dataclass(frozen=True)
class HookDecision:
    decision: Literal["allow", "deny", "annotate"] = "allow"
    reason: str = ""
    annotation: str = ""

    @classmethod
    def allow(cls, annotation: str = "") -> HookDecision:
        return cls("allow", annotation=annotation)

    @classmethod
    def deny(cls, reason: str) -> HookDecision:
        return cls("deny", reason=reason)

    def as_dict(self) -> dict:
        return {"decision": self.decision, "reason": self.reason, "annotation": self.annotation}


class HookRegistry:
    """In-memory registry mapping events to named handler callables.

    Handlers are ``(ctx) -> HookDecision`` callables supplied by the operator;
    the registry never imports or runs bundled text. Order is deterministic and
    a deny from any handler wins.
    """

    def __init__(self, *, max_handlers: int = 16):
        self.max_handlers = max_handlers
        self._handlers: dict[str, list[tuple[str, object]]] = {event: [] for event in HOOK_EVENTS}

    def register(self, event: HookEvent, name: str, handler) -> None:
        if event not in self._handlers:
            raise ValueError(f"Unknown hook event: {event}")
        if any(existing == name for existing, _ in self._handlers[event]):
            raise ValueError(f"Duplicate hook handler: {name}")
        total = sum(len(items) for items in self._handlers.values())
        if total >= self.max_handlers:
            raise ValueError("Hook handler limit reached")
        self._handlers[event].append((name, handler))

    def dispatch(
        self, ctx: HookContext, *, on_error: str = "deny",
    ) -> tuple[HookDecision, list[str]]:
        """Run handlers for an event and return an aggregate decision.

        ``on_error`` controls the fail mode: by default a raising handler denies
        the action (fail closed). Annotations are collected in handler order.
        """
        decisions: list[HookDecision] = []
        annotations: list[str] = []
        for _, handler in self._handlers.get(ctx.event, []):
            try:
                result = handler(ctx)
            except Exception as exc:  # noqa: BLE001 - hooks must fail closed
                result = HookDecision.deny(f"hook error: {type(exc).__name__}")
                if on_error != "deny":
                    result = HookDecision.allow()
            if not isinstance(result, HookDecision):
                result = HookDecision.allow()
            decisions.append(result)
            if result.annotation:
                annotations.append(result.annotation)
        if any(item.decision == "deny" for item in decisions):
            reason = next(item.reason for item in decisions if item.decision == "deny")
            return HookDecision.deny(reason or "denied by hook"), annotations
        return HookDecision.allow(), annotations

    def events(self) -> dict[str, int]:
        return {event: len(handlers) for event, handlers in self._handlers.items()}
