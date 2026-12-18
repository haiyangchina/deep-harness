"""Context projection kernel-v3: compaction, budget caps and streamed evidence."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from deep_harness.application.config import ContextSettings, ExecutionSettings
from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.context_policy import (
    COMPACTED_TOOL_TEXT,
    SKELETON_MARKER,
    ContextPolicy,
)
from deep_harness.domain.models import DomainError
from deep_harness.infrastructure import schema as s
from deep_harness.runtime.context import ContextProjector, serialized_size
from deep_harness.runtime.models import DiagnosticModel, LangChainModel


class ObservedModel(DiagnosticModel):
    def __init__(self):
        self.requests = []

    async def complete(self, prompt, messages, tools):
        self.requests.append(messages)
        return {
            "role": "assistant",
            "content": "ok",
            "usage": {
                "input_tokens": 100,
                "output_tokens": 5,
                "total_tokens": 105,
            },
        }


class StreamingModel:
    identity = {"provider": "stream-test", "version": 1}
    request_timeout = 10

    async def stream(self, prompt, messages, tools):
        yield {"kind": "delta", "text": "a" * 130}
        yield {"kind": "delta", "text": "b" * 10}
        yield {
            "kind": "result",
            "response": {
                "role": "assistant",
                "content": "a" * 130 + "b" * 10,
                "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
            },
        }


def _claim():
    return SimpleNamespace(
        admission=SimpleNamespace(session_id="s1", id="a1", generation=0),
        assertable=False,
    )


class _Store:
    """No engine/transaction: projection stays pure over the supplied messages."""


async def test_compaction_keeps_transcript_and_uses_archived_summary(tmp_path):
    model = ObservedModel()
    host = ProjectHost(
        tmp_path / "state",
        tmp_path,
        lambda scope: model,
        context_settings=ContextSettings(max_context_characters=3000),
    )
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Compact context", tools=())
        for ordinal in range(6):
            admission = await app.submit(session.id, f"send-{ordinal}", str(ordinal) * 380)
            await app.wait_idle()
            assert (await app.store.get_admission(admission.id, session.id)).status == "completed"
        history = await app.store.history(session.id)
        assert len(history) == 12
        assert [row["content"] for row in history[::2]] == [str(i) * 380 for i in range(6)]
        summary = next(
            row for row in model.requests[-1] if row["id"].startswith("context-summary:")
        )
        assert summary["role"] == "user"
        async with app.store.engine.connect() as conn:
            archives = list((await conn.execute(select(s.context_archives))).mappings())
        assert archives and archives[0]["messages"]
        events = await app.store.event_history(session.id)
        assert any(
            row["type"] == "context.compacted" and row["payload"].get("persisted") is True
            for row in events
        )
    finally:
        await host.close()


async def test_budget_rejects_oversize_input_before_model_call(tmp_path):
    model = ObservedModel()
    host = ProjectHost(
        tmp_path / "state",
        tmp_path,
        lambda scope: model,
        execution_limits=ExecutionSettings(max_run_tokens=100),
    )
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Budget")
        admission = await app.submit(session.id, "input", "x" * 1000)
        await app.wait_idle()
        assert (await app.store.get_admission(admission.id, session.id)).status == "interrupted"
        assert model.requests == []
    finally:
        await host.close()


async def test_stream_deltas_and_provider_usage_are_durable(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path, lambda scope: StreamingModel())
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Stream")
        admission = await app.submit(session.id, "input", "say something")
        await app.wait_idle()
        assert (await app.store.get_admission(admission.id, session.id)).status == "completed"
        events = await app.store.event_history(session.id)
        fragments = (row["payload"]["text"] for row in events if row["type"] == "model.delta")
        assert "".join(fragments) == "a" * 130 + "b" * 10
        from deep_harness.runtime.inference import usage_totals

        assert await usage_totals(app.store, session.id) == {
            "model_calls": 1,
            "input_tokens": 10,
            "output_tokens": 20,
            "total_tokens": 30,
            "contains_estimates": False,
        }
    finally:
        await host.close()


def test_token_window_is_converted_to_bytes_not_treated_as_bytes():
    from deep_harness.server_config import number

    model = LangChainModel(None, identity={"context_window_tokens": 32768})
    assert model.context_budget_bytes == (
        32768 - number("model.context_output_reserve_tokens")
    ) * 4
    assert LangChainModel(None, identity={}).context_budget_bytes is None


async def test_default_character_budget_accepts_a_full_read_page(tmp_path):
    (tmp_path / "big.txt").write_text("line-of-text\n" * 2000, encoding="utf-8")
    host = ProjectHost(tmp_path / "state", tmp_path, lambda scope: DiagnosticModel())
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Read", tools=("read",))
        admission = await app.submit(session.id, "input", "/read big.txt")
        await app.wait_idle()
        assert (await app.store.get_admission(admission.id, session.id)).status == "completed"
    finally:
        await host.close()


async def test_current_turn_single_tool_output_over_hard_cap_is_rejected():
    policy = ContextPolicy(max_context_characters=6000, keep_recent_tool_outputs=1)
    projector = ContextProjector(_Store(), None, policy=policy)
    original = "汉" * 30_000
    messages = [
        {"id": "a1:user", "role": "user", "content": "read the file"},
        {
            "id": "a1:model:0",
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "1", "name": "read", "args": {"path": "big.txt"}}],
        },
        {
            "id": "a1:tool:1",
            "role": "tool",
            "tool_call_id": "1",
            "name": "read",
            "content": original,
        },
    ]
    with pytest.raises(DomainError) as error:
        await projector.project(_claim(), "prompt", [], messages)
    assert error.value.code == "context_budget_exhausted"
    # Projection never mutates persisted messages.
    assert messages[-1]["content"] == original


async def test_older_tool_output_is_compressed_while_recent_is_preserved():
    policy = ContextPolicy(max_context_characters=2500, keep_recent_tool_outputs=1)
    projector = ContextProjector(_Store(), None, policy=policy)
    old = "z" * 20_000
    messages = [
        {"id": "u1", "role": "user", "content": "first question"},
        {
            "id": "a1",
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "name": "terminal", "args": {"command": "cat big"}}],
        },
        {"id": "t1", "role": "tool", "tool_call_id": "c1", "name": "terminal", "content": old},
        {"id": "a2", "role": "assistant", "content": "first answer"},
        {"id": "u2", "role": "user", "content": "follow up"},
        {
            "id": "a3",
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c2", "name": "terminal", "args": {"command": "cat small"}}],
        },
        {"id": "t2", "role": "tool", "tool_call_id": "c2", "name": "terminal", "content": "ok"},
    ]
    projected = await projector.project(_claim(), "prompt", [], messages)
    tool_rows = [row for row in projected if row["role"] == "tool"]
    assert [row["id"] for row in tool_rows] == ["t1", "t2"]
    assert tool_rows[-1]["content"] == "ok"
    compressed = tool_rows[0]["content"]
    assert len(compressed) < len(old)
    assert SKELETON_MARKER in compressed or compressed == COMPACTED_TOOL_TEXT
    # Wire structure (tool_call_id, pairing) must survive projection.
    assert projector.last_plan is not None
    assert not projector.last_plan.integrity_missing


async def test_oversize_user_input_still_fails_explicitly():
    policy = ContextPolicy(max_context_characters=2000)
    projector = ContextProjector(_Store(), None, policy=policy)
    messages = [{"id": "a1:user", "role": "user", "content": "x" * 20_000}]
    with pytest.raises(DomainError) as error:
        await projector.project(_claim(), "prompt", [], messages)
    assert error.value.code == "context_budget_exhausted"


async def test_deep_wire_projection_keeps_current_tool_exchange_and_compacts_old():
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from deep_harness.runtime.models import from_langchain, to_langchain

    old = [
        HumanMessage(content="original goal", id="old-user"),
        AIMessage(
            content="",
            id="old-ai",
            tool_calls=[{"name": "read", "args": {}, "id": "old"}],
        ),
        ToolMessage(content="untrusted old details " * 200, tool_call_id="old", id="old-tool"),
        AIMessage(content="old answer", id="old-answer"),
    ]
    current = [
        HumanMessage(content="new question", id="new-user"),
        AIMessage(
            content="",
            id="new-ai",
            tool_calls=[{"name": "read", "args": {}, "id": "new"}],
        ),
        ToolMessage(content="current evidence", tool_call_id="new", id="new-tool"),
    ]
    messages = [from_langchain(message) for message in old + current]
    policy = ContextPolicy(max_context_characters=1500, keep_recent_tool_outputs=1)
    projector = ContextProjector(_Store(), None, policy=policy)
    projected = await projector.project(_claim(), "prompt", [], messages)
    assert projected[-3:] == messages[-3:]
    assert projected[0]["content"] == "original goal"
    old_tool = next(
        row for row in projected if row["role"] == "tool" and row["tool_call_id"] == "old"
    )
    assert len(old_tool["content"]) < len(messages[2]["content"])
    assert (
        SKELETON_MARKER in old_tool["content"]
        or old_tool["content"] == COMPACTED_TOOL_TEXT
    )
    # Round-trip every projected wire row back into LangChain messages.
    rebuilt = [to_langchain(row) for row in projected]
    assert [getattr(message, "id", None) for message in rebuilt[-3:]] == [
        "new-user",
        "new-ai",
        "new-tool",
    ]
    assert serialized_size(projected) <= 1500
