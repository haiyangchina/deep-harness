"""Periodic schedules: deterministic ticks and idempotent admission keys."""

import pytest

from deep_harness.domain.models import DomainError
from deep_harness.domain.schedule import Schedule, ScheduleRegistry


def test_next_after_is_strictly_after_now():
    schedule = Schedule("s1", "Report status", 60, anchor_epoch=1000)
    assert schedule.next_after(999) == 1000
    assert schedule.next_after(1000) == 1060
    assert schedule.next_after(1030) == 1060


def test_submission_key_is_stable_and_unique_per_tick():
    schedule = Schedule("s1", "Report", 60, anchor_epoch=1000)
    first = schedule.submission_key(1000)
    assert first == schedule.submission_key(1000)
    assert first != schedule.submission_key(1060)
    assert first.startswith("schedule:")
    other = Schedule("s2", "Report", 60, anchor_epoch=1000)
    assert other.submission_key(1000) != first


def test_registry_fires_once_per_tick():
    registry = ScheduleRegistry()
    registry.add("daily", Schedule("s1", "Check", 60, anchor_epoch=1000))
    assert registry.due(now=1005) == [("daily", registry.get("daily").submission_key(1000))]
    assert registry.due(now=1006) == []  # no duplicate in same interval
    assert registry.due(now=1061)[0][0] == "daily"  # next tick
    assert registry.due(now=1062) == []


def test_registry_rejects_invalid_schedule():
    with pytest.raises(DomainError):
        Schedule("s1", "", 60, anchor_epoch=1000)
    with pytest.raises(DomainError):
        Schedule("s1", "text", 0, anchor_epoch=1000)


def test_registry_add_remove():
    registry = ScheduleRegistry()
    schedule = Schedule("s1", "text", 60, anchor_epoch=1000)
    registry.add("a", schedule)
    with pytest.raises(DomainError):
        registry.add("a", schedule)
    assert registry.remove("a") is True
    assert registry.remove("a") is False
    assert registry.all() == {}
