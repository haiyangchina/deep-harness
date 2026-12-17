"""Deterministic periodic schedule specifications.

Schedules are opt-in and explicit. This module computes fire times and stable
admission keys; it never starts work itself. The host owns the lifecycle and
uses the keys for idempotent submission, so a missed or repeated tick cannot
create duplicate work.
"""

import hashlib
import math
import time
from dataclasses import dataclass

from deep_harness.domain.models import DomainError


@dataclass(frozen=True)
class Schedule:
    """A fixed-interval schedule anchored at a wall-clock instant."""

    session_id: str
    text: str
    interval_seconds: float
    anchor_epoch: float

    def __post_init__(self):
        if not self.session_id or not self.text.strip():
            raise DomainError("schedule_invalid", "Schedule needs a session and non-empty text")
        if not math.isfinite(self.interval_seconds) or self.interval_seconds < 1:
            raise DomainError("schedule_invalid", "Interval must be at least one second")
        if not math.isfinite(self.anchor_epoch) or self.anchor_epoch <= 0:
            raise DomainError("schedule_invalid", "Anchor must be a positive epoch")

    def next_after(self, now: float | None = None) -> float:
        """Return the first fire time strictly after ``now``."""
        current = time.time() if now is None else now
        elapsed = current - self.anchor_epoch
        if elapsed < 0:
            return self.anchor_epoch
        periods = math.floor(elapsed / self.interval_seconds) + 1
        return self.anchor_epoch + periods * self.interval_seconds

    def submission_key(self, fire_epoch: float) -> str:
        """Stable, idempotent key for the admission created at ``fire_epoch``."""
        tick = int(round(fire_epoch / self.interval_seconds))
        digest = hashlib.sha256(
            f"{self.session_id}|{tick}|{self.text}".encode()
        ).hexdigest()[:24]
        return f"schedule:{digest}"


class ScheduleRegistry:
    """In-memory registry of active schedules for one host process."""

    def __init__(self):
        self._schedules: dict[str, Schedule] = {}
        self._last_fire: dict[str, float] = {}

    def add(self, identifier: str, schedule: Schedule, *, last_fire: float = 0) -> None:
        if not identifier or identifier in self._schedules:
            raise DomainError("schedule_exists", "Schedule id is invalid or already used")
        self._schedules[identifier] = schedule
        self._last_fire[identifier] = last_fire

    def remove(self, identifier: str) -> bool:
        self._last_fire.pop(identifier, None)
        return self._schedules.pop(identifier, None) is not None

    def get(self, identifier: str) -> Schedule | None:
        return self._schedules.get(identifier)

    def due(self, now: float | None = None) -> list[tuple[str, str]]:
        """Return ``(id, submission_key)`` for schedules due since last fire.

        A schedule fires at most once per tick: after reporting, its last-fire
        mark advances so repeated polling within the same interval cannot
        duplicate work. This complements idempotent admission keys.
        """
        current = time.time() if now is None else now
        result = []
        for identifier, schedule in self._schedules.items():
            fire = schedule.next_after(current - schedule.interval_seconds)
            if fire <= current and fire > self._last_fire.get(identifier, 0):
                result.append((identifier, schedule.submission_key(fire)))
                self._last_fire[identifier] = fire
        return result

    def all(self) -> dict[str, Schedule]:
        return dict(self._schedules)
