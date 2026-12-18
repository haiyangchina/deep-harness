"""Regression coverage for coding runs that reach the token budget.

The desktop screenshot that motivated this module showed a coding analysis run
ending in ``部分结果 [budget_exhausted]。未生成完整答复。`` even though the
finalizing reply had already been committed. The Deep guard applied the hard
budget ceiling to the tool-free finalization call; Standard did not.
"""

import json

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy import update
from test_atomic_tools import ScriptModel

from deep_harness.application.config import ExecutionSettings
from deep_harness.bootstrap import ProjectHost
from deep_harness.infrastructure import schema as s
from deep_harness.runtime.models import LangChainModel


class BudgetedAnswerModel(ScriptModel):
    """Scripted turns with an explicit token cost for every invocation."""

    from pydantic import Field

    turns: list[dict] = Field(default_factory=list)
    invocations: int = Field(default=0)

    def __init__(self, *, turns):
        super().__init__(calls=[], turns=turns)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.invocations += 1
        turn = self.turns[min(self.invocations - 1, len(self.turns) - 1)]
        if "tool" in turn:
            call = {**turn["tool"], "id": f"budget-step-{self.invocations}"}
            message = AIMessage(content="", tool_calls=[call])
        else:
            content = turn.get("content")
            if content is None:
                content = json.dumps(turn["report"])
            message = AIMessage(content=content)
        tokens = int(turn.get("tokens", 0))
        if tokens:
            message = message.model_copy(update={"usage_metadata": {
                "input_tokens": max(tokens - 10, 0),
                "output_tokens": 10,
                "total_tokens": tokens,
            }})
        return ChatResult(generations=[ChatGeneration(message=message)])


class RepeatedReadModel(ScriptModel):
    """Re-reads one file with different ranges, then produces a bounded report."""

    from pydantic import Field

    report_tokens: int = Field(default=0)
    explore_tokens: int = Field(default=0)
    invocations: int = Field(default=0)

    def __init__(self, *, report_tokens=0, explore_tokens=0):
        super().__init__(calls=[
            {"name": "read", "args": {"path": "main.py", "offset": index * 4 + 1}}
            for index in range(6)
        ], report_tokens=report_tokens, explore_tokens=explore_tokens)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.invocations += 1
        if str(messages[-1].content).startswith("Give the final coding report now"):
            usage = {
                "input_tokens": self.report_tokens,
                "output_tokens": 10,
                "total_tokens": self.report_tokens + 10,
            }
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="main.py defines greet.", usage_metadata=usage,
            ))])
        result = super()._generate(messages, stop, run_manager, **kwargs)
        if self.explore_tokens:
            usage = {
                "input_tokens": self.explore_tokens,
                "output_tokens": 0,
                "total_tokens": self.explore_tokens,
            }
            for generation in result.generations:
                generation.message = generation.message.model_copy(
                    update={"usage_metadata": usage}
                )
        return result


async def _run_analysis(tmp_path, model, *, limits):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "main.py").write_text("def greet():\n    return 1\n", encoding="utf-8")
    host = ProjectHost(
        tmp_path / "state", root, lambda _: LangChainModel(model), execution_limits=limits,
    )
    try:
        app = await host.application("default")
        session = await app.create_session(
            "create", "Coding", engine="deep", harness="coding", tools=("read",),
        )
        admission = await app.submit(session.id, "analysis", "检查项目代码结构并给出说明")
        await app.wait_idle()
        stopped = await app.store.get_admission(admission.id, session.id)
        return app, session, admission, stopped
    finally:
        await host.close()


async def test_repeated_read_closes_before_budget_exhaustion(tmp_path):
    model = RepeatedReadModel()
    app, session, admission, stopped = await _run_analysis(
        tmp_path, model, limits=ExecutionSettings(max_model_calls=8),
    )
    assert stopped.status == "completed", stopped.result
    report = json.loads(stopped.result)
    assert report["summary"] == "main.py defines greet."
    assert report["execution_evidence"]["reads"][0]["path"] == "main.py"
    # Five repeated reads trigger finalization; the sixth call produces the report.
    assert model.invocations == 6
    events = await app.store.event_history(session.id)
    assert any(
        event["type"] == "model.started"
        and event["payload"].get("phase") == "finalizing"
        for event in events
    )


async def test_finalizing_reply_survives_crossing_hard_token_budget(tmp_path):
    """The committed finalizing answer must not be discarded as interrupted."""
    # 90 / 100 tokens crosses the 85% finalization trigger but stays under the
    # hard ceiling; the bounded finalizing reply then crosses 100%.
    model = RepeatedReadModel(explore_tokens=90, report_tokens=100_000)
    app, session, admission, stopped = await _run_analysis(
        tmp_path, model, limits=ExecutionSettings(max_run_tokens=100),
    )
    assert stopped.status == "completed", stopped.result
    assert json.loads(stopped.result)["summary"] == "main.py defines greet."
    events = await app.store.event_history(session.id)
    assert any(
        event["type"] == "model.started"
        and event["payload"].get("phase") == "finalizing"
        for event in events
    )


@pytest.mark.parametrize("with_finalizing", [True, False])
async def test_budget_exhausted_partial_can_retry_summary(tmp_path, monkeypatch, with_finalizing):
    """Existing interrupted runs retain a summary-only recovery path."""
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "main.py").write_text("def greet():\n    return 1\n", encoding="utf-8")
    model = RepeatedReadModel()
    host = ProjectHost(
        tmp_path / "state", root, lambda _: LangChainModel(model),
        execution_limits=ExecutionSettings(max_model_calls=2),
    )
    try:
        app = await host.application("default")
        session = await app.create_session(
            "create", "Coding", engine="deep", harness="coding", tools=("read",),
        )
        admission = await app.submit(session.id, "summary", "总结项目")
        await app.wait_idle()
        stopped = await app.store.get_admission(admission.id, session.id)
        assert stopped.status == "completed"
        # Model the previously recorded interrupted budget result. A run that
        # exhausted its budget during exploration has no finalizing event yet
        # still has confirmed evidence, so summary-only retry must work too.
        async with app.store.transaction() as conn:
            await conn.execute(
                update(s.admissions)
                .where(s.admissions.c.id == admission.id)
                .values(
                    status="interrupted",
                    result="部分结果 [budget_exhausted]。未生成完整答复。\n- 已读取 `main.py`",
                )
            )
            if with_finalizing:
                await app.store.append_event(
                    conn, session.id, "model.started",
                    {"id": f"{admission.id}:deep:model:final", "admission_id": admission.id,
                     "phase": "finalizing"},
                )
        claimed = await app.retry_summary(session.id, admission.id)
        assert claimed.status == "started"
        await app.wait_idle()
        recovered = await app.store.get_admission(admission.id, session.id)
        assert recovered.status == "completed", recovered.result
        assert json.loads(recovered.result)["summary"]
    finally:
        await host.close()


async def test_unlimited_run_tokens_keeps_exploring_without_finalization(tmp_path):
    """max_run_tokens=0 disables the cumulative token fuse entirely."""
    model = BudgetedAnswerModel(turns=[
        {"tool": {"name": "read", "args": {"path": "main.py"}}, "tokens": 1_000_000},
        {"tool": {"name": "read", "args": {"path": "main.py", "offset": 2}}, "tokens": 1_000_000},
        {"content": "最终答复：main.py 定义了 greet。", "tokens": 1_000_000},
    ])
    app, session, admission, stopped = await _run_analysis(
        tmp_path,
        model,
        limits=ExecutionSettings(max_run_tokens=0, max_model_calls=8),
    )
    assert stopped.status == "completed", stopped.result
    assert "最终答复" in json.loads(stopped.result)["summary"]
    events = await app.store.event_history(session.id)
    assert not any(
        event["type"] == "model.started"
        and event["payload"].get("phase") == "finalizing"
        for event in events
    )
    assert model.invocations == 3


async def test_tool_free_final_answer_survives_budget_overshoot(tmp_path):
    """The exact production incident: the last natural answer crosses the ceiling.

    One tool call costs 30 tokens, then the final tool-free answer costs 80:
    the run is at 30/100 (below the 85% trigger and below 30+30 reserve), the
    answer pushes the total to 110, and the old post-call check replaced the
    committed answer with ``部分结果 [budget_exhausted]``.
    """
    model = BudgetedAnswerModel(turns=[
        {"tool": {"name": "read", "args": {"path": "main.py"}}, "tokens": 30},
        {"content": "最终答复：main.py 定义了 greet。", "tokens": 80},
    ])
    app, session, admission, stopped = await _run_analysis(
        tmp_path, model, limits=ExecutionSettings(max_run_tokens=100),
    )
    assert stopped.status == "completed", stopped.result
    assert "最终答复" in json.loads(stopped.result)["summary"]
    events = await app.store.event_history(session.id)
    assert not any(
        event["type"] == "model.started"
        and event["payload"].get("phase") == "finalizing"
        for event in events
    )
    assert model.invocations == 2


async def test_reserve_triggers_finalization_before_the_next_call_overshoots(tmp_path):
    """The 85% ratio left less headroom than one call costs; reserve fixes that."""
    model = BudgetedAnswerModel(turns=[
        {"tool": {"name": "read", "args": {"path": "main.py"}}, "tokens": 40},
        {"tool": {"name": "read", "args": {"path": "main.py", "offset": 2}}, "tokens": 40},
        {"content": "main.py defines greet.", "tokens": 5000},
    ])
    app, session, admission, stopped = await _run_analysis(
        tmp_path, model, limits=ExecutionSettings(max_run_tokens=100, max_model_calls=8),
    )
    assert stopped.status == "completed", stopped.result
    assert json.loads(stopped.result)["summary"] == "main.py defines greet."
    events = await app.store.event_history(session.id)
    assert sum(
        event["type"] == "model.started"
        and event["payload"].get("phase") == "finalizing"
        for event in events
    ) == 1
    assert model.invocations == 3


async def test_finalization_keeps_full_conversation_instead_of_evidence_digest(tmp_path):
    """The closing call sees the real tool output and appends one Markdown instruction."""
    seen: list[list[tuple[str, str]]] = []

    class RecordingModel(ScriptModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if not any(message.type == "tool" for message in messages):
                answer = AIMessage(content="", tool_calls=[{
                    "id": "read-1", "name": "read", "args": {"path": "main.py"},
                }])
            else:
                seen.append([(message.type, str(message.content)) for message in messages])
                answer = AIMessage(content="main.py 定义了 greet。")
            return ChatResult(generations=[ChatGeneration(message=answer)])

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "main.py").write_text("def greet():\n    return 'unique-sentinel'\n", encoding="utf-8")
    host = ProjectHost(
        tmp_path / "state", root, lambda _: LangChainModel(RecordingModel(calls=[])),
        execution_limits=ExecutionSettings(max_model_calls=2),
    )
    try:
        app = await host.application("default")
        session = await app.create_session(
            "create", "Coding", engine="deep", harness="coding", tools=("read",),
        )
        admission = await app.submit(session.id, "analysis", "检查项目代码结构并给出说明")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        assert result.status == "completed", result.result
        assert json.loads(result.result)["summary"] == "main.py 定义了 greet。"
        assert len(seen) == 1
        closing = seen[0]
        assert any(kind == "tool" and "unique-sentinel" in text for kind, text in closing)
        assert closing[-1][0] == "human"
        assert closing[-1][1].startswith("Give the final coding report now")
    finally:
        await host.close()


async def test_overshooting_tool_batch_is_not_committed_and_finalizes(tmp_path):
    """An under-predicted tool call is dropped instead of executed over budget."""
    model = BudgetedAnswerModel(turns=[
        {"tool": {"name": "read", "args": {"path": "main.py"}}, "tokens": 10},
        {"tool": {"name": "read", "args": {"path": "main.py", "offset": 2}}, "tokens": 200},
        {"content": "main.py defines greet.", "tokens": 5000},
    ])
    app, session, admission, stopped = await _run_analysis(
        tmp_path, model, limits=ExecutionSettings(max_run_tokens=100, max_model_calls=8),
    )
    assert stopped.status == "completed", stopped.result
    assert json.loads(stopped.result)["summary"] == "main.py defines greet."
    events = await app.store.event_history(session.id)
    assert sum(
        event["type"] == "model.started"
        and event["payload"].get("phase") == "finalizing"
        for event in events
    ) == 1
    # The second read was discarded, not executed; only the first one ran.
    assert sum(
        event["type"] == "tool.started" and event["payload"].get("tool") == "read"
        for event in events
    ) == 1
    assert model.invocations == 3
