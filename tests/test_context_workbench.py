"""Explicit context budgets, continuation packages and integrity checks."""

import pytest

from deep_harness.application.config import ExecutionSettings
from deep_harness.domain.context_workbench import (
    AUTHORITATIVE_FACTS,
    COMPACTION_THRESHOLD,
    BudgetBlock,
    ContextBudget,
    ContinuationPackage,
    budget_from_limits,
    check_integrity,
)
from deep_harness.domain.models import DomainError


def test_budget_flags_threshold_and_overflow():
    budget = ContextBudget(
        blocks=(
            BudgetBlock("system", 100, 85),
            BudgetBlock("session", 100, 10),
        )
    )
    assert budget.total_limit() == 200
    assert budget.total_current() == 95
    assert budget.needs_compaction() is True  # system block at 85%
    assert budget.overflowing() == ()

    overflow = ContextBudget(blocks=(BudgetBlock("session", 100, 120),))
    assert overflow.overflowing() == ("session",)


def test_budget_below_threshold_is_stable():
    budget = ContextBudget(blocks=(BudgetBlock("session", 100, 50),))
    assert budget.needs_compaction() is False
    assert COMPACTION_THRESHOLD == 0.8


def test_budget_from_limits_reuses_fixed_cost_accounting():
    from deep_harness.server_config import number

    limits = ExecutionSettings(max_context_characters=2000, summary_characters=256)
    overhead = number("execution.prompt_overhead_chars")
    budget = budget_from_limits(limits, prompt_chars=100, tools_chars=50, summary_chars=0)
    fixed = next(block for block in budget.blocks if block.name == "fixed")
    assert fixed.current_chars == 100 + 50 + overhead
    session = next(block for block in budget.blocks if block.name == "session")
    assert session.limit_chars == 2000 - (100 + 50 + overhead) - 0


def test_continuation_package_render_contains_all_sections():
    package = ContinuationPackage(
        goal="Fix the bug",
        acceptance=("tests pass",),
        plan=("read", "patch"),
        blockers=("needs approval",),
        facts={"effect_result": "applied"},
        artifacts=("patch.diff",),
        async_tasks=("research-1",),
        approvals=("i-1",),
        permission_mode="ask",
        budget_snapshot={"tokens": 1000},
        next_step="request approval",
    )
    rendered = package.render()
    for fragment in (
        "Goal: Fix the bug", "tests pass", "needs approval", "effect_result: applied",
        "patch.diff", "research-1", "Permission mode: ask", "tokens: 1000", "Next step:",
    ):
        assert fragment in rendered


def test_integrity_reports_missing_authoritative_facts():
    package = ContinuationPackage(goal="g", facts={})
    report = check_integrity(package, required_facts=("approval", "effect_result"))
    assert report.ok is False
    assert set(report.missing) == {"approval", "effect_result"}
    assert report.as_dict()["ok"] is False


def test_integrity_passes_when_facts_present():
    package = ContinuationPackage(goal="g", facts={"approval": "granted"})
    report = check_integrity(
        package,
        required_facts=("approval",),
        required_operations=("select", "compress", "isolate", "write"),
    )
    assert report.ok is True
    assert report.missing == ()


def test_integrity_rejects_unknown_operation():
    package = ContinuationPackage(goal="g")
    with pytest.raises(DomainError):
        check_integrity(package, required_operations=("delete",))


def test_authoritative_fact_vocabulary_is_closed():
    assert "approval" in AUTHORITATIVE_FACTS
    assert "effect_result" in AUTHORITATIVE_FACTS
    assert "budget_consumption" in AUTHORITATIVE_FACTS
    assert len(AUTHORITATIVE_FACTS) == len(set(AUTHORITATIVE_FACTS))
