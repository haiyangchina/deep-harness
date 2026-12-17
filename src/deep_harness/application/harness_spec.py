"""Frozen task tiers for tool grants, delegation and reports."""

from dataclasses import asdict, dataclass
from typing import get_args

from deep_harness.domain.context_policy import KERNEL_VERSION
from deep_harness.domain.models import Harness


@dataclass(frozen=True)
class HarnessSpec:
    key: Harness
    read_only: bool
    subagents: tuple[str, ...]
    report: bool
    context: str = KERNEL_VERSION

    def as_dict(self) -> dict:
        value = asdict(self)
        value["subagents"] = list(self.subagents)
        return value


SPECS: dict[Harness, HarnessSpec] = {
    "general": HarnessSpec(key="general", read_only=False, subagents=(), report=False),
    "coding": HarnessSpec(
        key="coding", read_only=False, subagents=("research", "coding", "review"), report=True
    ),
    "research": HarnessSpec(key="research", read_only=True, subagents=("research",), report=True),
    "research_web": HarnessSpec(
        key="research_web", read_only=True, subagents=("research",), report=True
    ),
    "unified": HarnessSpec(
        key="unified", read_only=False, subagents=("research", "coding", "review"), report=True
    ),
}


HARNESSES: tuple[Harness, ...] = get_args(Harness)
# Only the unified tier is exposed to clients. Legacy names remain accepted as
# aliases for existing sessions and explicit CLI/API callers.
PUBLIC_HARNESSES: tuple[Harness, ...] = ("unified",)


def normalize_harness(harness: Harness | str | None) -> Harness:
    """Map deprecated tier names to ``unified``; unknown values raise.

    ``general`` is preserved as the explicit Standard/diagnostic escape hatch
    for offline tests; it is never offered in the UI.
    """
    if harness is None:
        return "unified"
    if harness in {"coding", "research", "research_web"}:
        return "unified"
    if harness not in HARNESSES:
        raise ValueError(f"Unknown harness: {harness}")
    return harness


def spec_for(harness: Harness) -> HarnessSpec:
    """Return the frozen spec for a harness, rejecting unknown names."""
    try:
        return SPECS[harness]
    except KeyError as exc:
        raise ValueError(f"Unknown harness: {harness}") from exc


def manifest() -> dict:
    """Serializable harness-tier description consumed by CLI, HTTP and desktop."""
    return {
        "harnesses": list(HARNESSES),
        "context_policy": KERNEL_VERSION,
        "specs": {key: SPECS[key].as_dict() for key in HARNESSES},
    }
