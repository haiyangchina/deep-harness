"""Regression coverage for coding runs that reach the token budget.

The desktop screenshot that motivated this module showed a coding analysis run
ending in ``部分结果 [budget_exhausted]。未生成完整答复。`` even though the
finalizing reply had already been committed. The Deep guard applied the hard
budget ceiling to the tool-free finalization call; Standard did not.
"""

import json

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy import update
from test_atomic_tools import ScriptModel

from deep_harness.application.config import ExecutionSettings
from deep_harness.bootstrap import ProjectHost
from deep_harness.infrastructure import schema as s
from deep_harness.runtime.models import LangChainModel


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
            report = {
                "summary": "main.py defines greet.",
                "evidence": [{"source": "main.py:1", "observation": "Defines greet"}],
                "changes": [], "tests": [], "limitations": [],
            }
            usage = {
                "input_tokens": self.report_tokens,
                "output_tokens": 10,
                "total_tokens": self.report_tokens + 10,
            }
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content=json.dumps(report), usage_metadata=usage,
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


async def test_budget_exhausted_partial_can_retry_summary(tmp_path, monkeypatch):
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
        # Model the previously recorded interrupted budget result with a
        # finalizing event already present, as in the failing desktop session.
        async with app.store.transaction() as conn:
            await conn.execute(
                update(s.admissions)
                .where(s.admissions.c.id == admission.id)
                .values(
                    status="interrupted",
                    result="部分结果 [budget_exhausted]。未生成完整答复。\n- 已读取 `main.py`",
                )
            )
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
