"""Orchestration contracts wired into the delegation return path."""

import json

import pytest

from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError
from deep_harness.domain.orchestration import (
    RESEARCH_RETURN_CONTRACT,
    mode_prompt_suffix,
    resolve_mode,
)
from deep_harness.runtime.agent import specialist_guide
from deep_harness.runtime.models import LangChainModel
from tests.test_deep_runtime import DeepTestModel


class ModeDelegatingModel(DeepTestModel):
    """Parent delegates with an explicit orchestration mode; child returns a marker."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if any(message.type == "tool" for message in messages):
            return _result("teammate")
        return _result(
            "",
            tool_calls=[{
                "id": "delegate-mode",
                "name": "delegate_task",
                "args": {
                    "kind": "research",
                    "task": "inspect the workspace",
                    "mode": "teammate",
                },
            }],
        )


def _result(content, tool_calls=None):
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    answer = AIMessage(content=content, tool_calls=tool_calls or [])
    return ChatResult(generations=[ChatGeneration(message=answer)])


def test_mode_suffix_enters_child_prompt():
    """A teammate mode suffix travels into the child's frozen prompt."""
    suffix = mode_prompt_suffix(resolve_mode("teammate"), kind="research")
    assert RESEARCH_RETURN_CONTRACT in suffix
    assert "independent context" in suffix
    guide = f"{specialist_guide('research')}\n\n{suffix}"
    assert "durable findings" in guide


def test_worktree_suffix_and_constraint():
    suffix = mode_prompt_suffix(resolve_mode("worktree"), kind="coding")
    assert "isolated git worktree" in suffix
    assert resolve_mode("fork").isolated_worktree is False


@pytest.mark.asyncio
async def test_delegate_with_mode_completes(tmp_path):
    host = ProjectHost(
        tmp_path / "state", tmp_path, lambda scope: LangChainModel(ModeDelegatingModel())
    )
    try:
        app = await host.application("deep")
        session = await app.create_session("create", "frozen", ("delegate_task",), engine="deep")
        admission = await app.submit(session.id, "send", "delegate")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        assert result.status == "completed"
        history = await app.store.history(session.id)
        assert history[2]["content"] == "teammate"
    finally:
        await host.close()


def test_strict_summary_validation(monkeypatch):
    """Strict mode rejects free-form research output and accepts bounded JSON."""
    from deep_harness.runtime import deep as deep_module

    monkeypatch.setattr(deep_module, "setting", lambda key: True)
    engine = object.__new__(deep_module.HarnessRuntime)
    with pytest.raises(DomainError, match="summary contract"):
        engine._apply_return_contract(
            "free form", kind="research", mode=resolve_mode("fork"), arguments={}
        )
    bounded = json.dumps({"files": ["a.py"], "findings": ["a.py:1 x"]})
    output = engine._apply_return_contract(
        bounded, kind="research", mode=resolve_mode("fork"), arguments={}
    )
    assert json.loads(output)["summary"]["files"] == ["a.py"]


def test_adversarial_verification_attaches_checker_prompt(monkeypatch):
    from deep_harness.runtime import deep as deep_module

    monkeypatch.setattr(deep_module, "setting", lambda key: True)
    engine = object.__new__(deep_module.HarnessRuntime)
    output = engine._apply_return_contract(
        "implemented", kind="coding", mode=resolve_mode("fork"),
        arguments={"verify": True, "task": "add caching"},
    )
    payload = json.loads(output)
    assert payload["result"] == "implemented"
    assert "independent checker" in payload["verification"]["checker_prompt"]
