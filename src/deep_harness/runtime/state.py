"""Explicit runtime state for an agent turn.

Production agent runtimes treat a turn as a mutable run, not a single API call:
compaction, finalization, token recovery and tool replay all rewrite it. This
module makes those fields an explicit, serializable object shared by both
engines. It is a runtime type (it may be handed to framework code) but holds no
framework dependency itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from deep_harness.domain.cache_metrics import CacheMeter
from deep_harness.domain.identity import fingerprint


@dataclass
class RuntimeState:
    """Cross-iteration state for one admission's run."""

    step: int = 0
    tool_count: int = 0
    turn_count: int = 0
    auto_compact_tracking: dict = field(default_factory=dict)
    finalization_attempted: bool = False
    finalization_reason: str = ""
    pending_tool_summary: str = ""
    cache_prefix: str = ""
    pending_interrupt: dict | None = None
    context_revision: int = 0
    compaction_level: str = "L0"
    context_tokens: int = 0
    context_estimated: bool = False
    summary_calls: int = 0
    prefix_observations: list[dict] = field(default_factory=list)
    stop_gate_rejections: int = 0
    handoff_requested: bool = False
    cache_meter: CacheMeter = field(default_factory=CacheMeter)

    def observe_prefix(self, prefix: str, *, caused_by: str = "unknown") -> bool:
        """Record the prompt prefix; return True when it changed."""
        changed = prefix != self.cache_prefix
        if changed:
            observation = self.cache_meter.observe(prefix, caused_by=caused_by)
            self.cache_prefix = prefix
            record = {
                "fingerprint": prefix,
                "previous_fingerprint": observation.previous_prefix,
                "hit": observation.hit,
                "invalidation": observation.invalidation,
            }
            self.prefix_observations.append(record)
            if len(self.prefix_observations) > 64:
                self.prefix_observations = self.prefix_observations[-64:]
        return changed

    def mark_finalizing(self, reason: str) -> None:
        self.finalization_attempted = True
        self.finalization_reason = reason

    def as_dict(self) -> dict:
        return {
            "step": self.step,
            "tool_count": self.tool_count,
            "turn_count": self.turn_count,
            "finalization_attempted": self.finalization_attempted,
            "finalization_reason": self.finalization_reason,
            "cache_prefix_fingerprint": fingerprint(self.cache_prefix) if self.cache_prefix else "",
            "context_revision": self.context_revision,
            "compaction_level": self.compaction_level,
            "context_tokens": self.context_tokens,
            "context_estimated": self.context_estimated,
            "summary_calls": self.summary_calls,
            "prefix_observations": list(self.prefix_observations),
            "cache": self.cache_meter.summary(),
            "stop_gate_rejections": self.stop_gate_rejections,
            "handoff_requested": self.handoff_requested,
        }

    @classmethod
    def from_graph(cls, state: dict) -> RuntimeState:
        """Reconstruct a runtime state from a LangGraph state dict."""
        obj = cls()
        obj.step = int(state.get("step", 0))
        obj.tool_count = int(state.get("tool_count", 0))
        obj.finalization_attempted = bool(state.get("finalizing", False))
        return obj
