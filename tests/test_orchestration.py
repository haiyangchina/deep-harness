"""Tests for sub-agent orchestration modes and summary-return contracts."""

import json

import pytest

from deep_harness.application.tools import DelegateTaskArgs
from deep_harness.domain.orchestration import (
    ResearchSummary,
    adversarial_plan,
    resolve_mode,
)


def test_default_mode_is_fork_for_compatibility():
    mode = resolve_mode(None)
    assert mode.name == "fork"
    assert mode.inherits_context is True


def test_mode_properties():
    assert resolve_mode("teammate").communicates_by_file
    assert resolve_mode("worktree").isolated_worktree
    assert not resolve_mode("fork").isolated_worktree


def test_unknown_mode_rejected():
    with pytest.raises(ValueError):
        resolve_mode("bogus")


def test_research_summary_enforces_budgets():
    summary = ResearchSummary(files=["a.py", "b.py"], findings=["a.py:1 does X"])
    payload = json.loads(summary.render())
    assert payload["files"] == ["a.py", "b.py"]
    assert payload["findings"] == ["a.py:1 does X"]
    with pytest.raises(ValueError):
        ResearchSummary(files=[f"f{i}.py" for i in range(30)]).validate()


def test_empty_summary_rejected():
    with pytest.raises(ValueError):
        ResearchSummary().validate()


def test_adversarial_plan_separates_executor_and_checker():
    plan = adversarial_plan("add cache", "must not break existing calls")
    checker = plan.checker_prompt("done")
    assert "independent checker" in checker
    assert "must not break existing calls" in checker


def test_delegate_args_accept_mode_and_backward_compatible():
    minimal = DelegateTaskArgs(kind="research", task="find auth")
    assert minimal.mode is None
    with_mode = DelegateTaskArgs(kind="research", task="find auth", mode="worktree")
    assert with_mode.mode == "worktree"
