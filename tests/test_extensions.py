"""Tests for hooks, layered skills and plan mode."""

import pytest

from deep_harness.application.hooks import HookBus
from deep_harness.domain.hooks import HookContext, HookDecision
from deep_harness.domain.models import DomainError
from deep_harness.domain.plan import (
    PLAN_MODE_READ_TOOLS,
    Plan,
    PlanStep,
    is_plan_read_tool,
)
from deep_harness.infrastructure.knowledge import (
    render_prompt,
    render_prompt_layered,
    render_skill_tier2,
    skill_tier1,
)


def test_hook_registry_fail_closed_on_handler_error():
    bus = HookBus()
    bus.enabled = True

    def bad(_ctx):
        raise RuntimeError("boom")

    bus.register("PreToolUse", "bad", bad)
    decision, _ = bus.registry.dispatch(HookContext("PreToolUse", tool_name="terminal"))
    assert decision.decision == "deny"


def test_hook_deny_wins_and_annotation_collected():
    bus = HookBus()
    bus.enabled = True
    bus.register("PreToolUse", "note", lambda ctx: HookDecision.allow(annotation="careful"))
    bus.register("PreToolUse", "block", lambda ctx: HookDecision.deny("nope"))
    decision, annotations = bus.pre_tool(tool_name="terminal")
    assert decision.decision == "deny"
    assert "careful" in annotations


def test_hook_enforce_raises_domain_error():
    bus = HookBus()
    with pytest.raises(DomainError) as exc:
        bus.enforce(HookDecision.deny("blocked"))
    assert exc.value.code == "hook_denied"


def test_hooks_disabled_are_noop():
    bus = HookBus()
    bus.register("PreToolUse", "block", lambda ctx: HookDecision.deny("nope"))
    decision, annotations = bus.pre_tool(tool_name="terminal")
    assert decision.decision == "allow"
    assert annotations == []


def test_duplicate_and_unknown_hook_registration():
    bus = HookBus()
    bus.register("Stop", "a", lambda ctx: HookDecision.allow())
    with pytest.raises(ValueError):
        bus.register("Stop", "a", lambda ctx: HookDecision.allow())
    with pytest.raises(ValueError):
        bus.register("Bogus", "b", lambda ctx: HookDecision.allow())


def test_skill_layered_rendering_keeps_bodies_out_of_prefix():
    body = "---\nname: review\ndescription: Review code\n---\nDo the review carefully."
    snapshot = {
        "skills": [{"name": "review", "description": "Review code", "body": body}],
        "memories": [],
    }
    full = render_prompt("Base", snapshot)
    layered = render_prompt_layered("Base", snapshot)
    assert "Do the review carefully" in full
    assert "Do the review carefully" not in layered
    assert "review" in skill_tier1(snapshot)
    assert "Do the review carefully" in render_skill_tier2(snapshot, "review")


def test_plan_render_and_digest():
    plan = Plan(
        title="Add cache",
        objective="Reduce tokens",
        steps=[PlanStep("Add module", ("src/cache.py",), "reuse across engines")],
        risks=["prefix churn"],
        verification=["pytest -q"],
        evidence=["src/a.py:1"],
    )
    text = plan.render()
    assert "# Add cache" in text
    assert "src/cache.py" in text
    assert plan.digest in text
    assert plan.digest == Plan(
        title="Add cache", objective="Reduce tokens",
        steps=[PlanStep("Add module", ("src/cache.py",), "reuse across engines")],
        risks=["prefix churn"], verification=["pytest -q"], evidence=["src/a.py:1"],
    ).digest


def test_plan_mode_is_read_only():
    assert is_plan_read_tool("read_files")
    assert "terminal" not in PLAN_MODE_READ_TOOLS
    assert not is_plan_read_tool("write")
