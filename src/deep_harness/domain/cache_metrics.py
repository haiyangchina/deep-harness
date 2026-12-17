"""Prompt-cache observability: hit tracking and invalidation-cause taxonomy.

Provider prefix caching is economically significant for long agent runs. This
module records whether the static prefix stayed stable between projections and
classifies the reason when it changed, mirroring the class of cache-invalidation
tracking production agents perform. It is pure and keeps no global state.
"""

from __future__ import annotations

from dataclasses import dataclass, field

INVALIDATION_CAUSES = (
    "model_switch",
    "tool_list_changed",
    "tool_order_changed",
    "system_prompt_changed",
    "sandbox_changed",
    "repo_map_changed",
    "skill_layer_changed",
    "unknown",
)


@dataclass
class CacheObservation:
    previous_prefix: str
    current_prefix: str
    caused_by: str = "unknown"

    @property
    def hit(self) -> bool:
        return self.previous_prefix != "" and self.previous_prefix == self.current_prefix

    @property
    def invalidation(self) -> str | None:
        if self.hit or not self.previous_prefix:
            return None
        return self.caused_by if self.caused_by in INVALIDATION_CAUSES else "unknown"

    def as_dict(self) -> dict:
        return {
            "hit": self.hit,
            "prefix_chars": len(self.current_prefix),
            "invalidation": self.invalidation,
        }


@dataclass
class CacheMeter:
    """Accumulates cache observations for a single session."""

    prefix: str = ""
    observations: list[CacheObservation] = field(default_factory=list)

    def observe(self, prefix: str, *, caused_by: str = "unknown") -> CacheObservation:
        record = CacheObservation(self.prefix, prefix, caused_by)
        self.observations.append(record)
        self.prefix = prefix
        return record

    @property
    def hit_rate(self) -> float:
        if not self.observations:
            return 0.0
        return sum(1 for item in self.observations if item.hit) / len(self.observations)

    def summary(self) -> dict:
        causes: dict[str, int] = {}
        for item in self.observations:
            if item.invalidation:
                causes[item.invalidation] = causes.get(item.invalidation, 0) + 1
        return {
            "observations": len(self.observations),
            "hits": sum(1 for item in self.observations if item.hit),
            "hit_rate": round(self.hit_rate, 4),
            "invalidations": causes,
        }
