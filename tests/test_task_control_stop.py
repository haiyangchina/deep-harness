"""Operator "stop" control: WorkBuddy-style terminate-and-continue.

A stop settles the current turn as a clean non-blocking terminal state, keeps
committed output, and leaves the session free for the next message. An
outstanding dispatched effect still settles as ``unknown`` and is never
retried automatically.
"""

import asyncio

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr
from test_atomic_tools import ScriptModel

from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError
from deep_harness.runtime.models import LangChainModel


class BlockingModel(ScriptModel):
    """Emits one streamed text delta, then blocks until released or cancelled."""

    _delta: str = PrivateAttr(default="前半段回复")
    _started: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)
    _released: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)

    def __init__(self, *args, delta="前半段回复", **kwargs):
        super().__init__(*args, **kwargs)
        self._delta = delta
        self._started = asyncio.Event()
        self._released = asyncio.Event()

    @property
    def started(self):
        return self._started

    @property
    def released(self):
        return self._released

    async def astream(self, messages, stop=None, run_manager=None, **kwargs):
        self._started.set()
        yield AIMessage(content=self._delta)
        await self._released.wait()

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        answer = AIMessage(content="完整答复")
        return ChatResult(generations=[ChatGeneration(message=answer)])


async def _wait_started(model, wait_seconds=8):
    async with asyncio.timeout(wait_seconds):
        await model.started.wait()


async def test_stop_settles_started_as_stopped_and_skips_later_write(tmp_path):
    model = BlockingModel(
        calls=[{"name": "write", "args": {"path": "output.txt", "content": "done"}}]
    )
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("default")
        session = await app.create_session(
            "create", "Stop mid-model", ("write",), engine="standard", permission_mode="full",
            full_access_acknowledged=True,
        )
        admission = await app.submit(session.id, "run", "Write file")
        await _wait_started(model)
        result = await app.task_control(session.id, "stop")
        assert result["latest_status"] == "stopped"
        await app.wait_idle()
        row = await app.store.get_admission(admission.id, session.id)
        assert row.status == "stopped", row.result
        assert not (tmp_path / "output.txt").exists()
    finally:
        await host.close()


async def test_stop_keeps_pause_marker_cleared_and_allows_next_submit(tmp_path):
    model = BlockingModel(calls=[])
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("default")
        session = await app.create_session("create", "Stop then continue", (), engine="standard")
        first = await app.submit(session.id, "one", "First")
        await _wait_started(model)
        await app.task_control(session.id, "pause")
        await app.task_control(session.id, "stop")
        assert not (await app.task_control(session.id))["pause_requested"]
        await app.wait_idle()
        row = await app.store.get_admission(first.id, session.id)
        assert row.status == "stopped"
        # stopped is not blocking: a follow-up submit is scheduled normally.
        follow = await app.submit(session.id, "two", "继续")
        assert follow.status == "queued"
    finally:
        await host.close()


async def test_stop_persists_partial_text_into_context(tmp_path):
    model = BlockingModel(calls=[], delta="这是我写到一半的答复")
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("default")
        session = await app.create_session("create", "Partial", (), engine="standard")
        admission = await app.submit(session.id, "run", "Say something")
        await _wait_started(model)
        await app.task_control(session.id, "stop")
        await app.wait_idle()
        history = await app.store.history(session.id)
        partials = [m for m in history if m.get("partial") and m["id"].startswith(admission.id)]
        assert partials, "expected a partial assistant message in context"
        assert "这是我写到一半的答复" in partials[0]["content"]
        assert partials[0]["role"] == "assistant"
        assert partials[0].get("host_generated") is True
    finally:
        await host.close()


async def test_stop_of_queued_admission_is_non_blocking(tmp_path):
    started = asyncio.Event()
    release = asyncio.Event()

    class HoldModel(ScriptModel):
        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            started.set()
            await release.wait()
            return self._generate(messages, stop, run_manager, **kwargs)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            answer = AIMessage(content="ok")
            return ChatResult(generations=[ChatGeneration(message=answer)])

    model = HoldModel(calls=[])
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("default")
        session = await app.create_session("create", "Queued stop", (), engine="standard")
        running = await app.submit(session.id, "one", "Running")
        queued = await app.submit(session.id, "two", "Queued")
        async with asyncio.timeout(8):
            await started.wait()
        await app.task_control(session.id, "stop")
        release.set()
        await app.wait_idle()
        running_row = await app.store.get_admission(running.id, session.id)
        queued_row = await app.store.get_admission(queued.id, session.id)
        assert running_row.status == "stopped"
        assert queued_row.status == "stopped"
        # Neither state blocks a new submission.
        follow = await app.submit(session.id, "three", "继续")
        assert follow.status == "queued"
    finally:
        release.set()
        await host.close()


async def test_stop_of_waiting_approval_clears_wait(tmp_path):
    model = ScriptModel(
        calls=[{"name": "terminal", "args": {"command": "echo hi", "purpose": "verify"}}]
    )
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("default")
        session = await app.create_session(
            "create", "Approval stop", ("terminal",), engine="standard",
            permission_mode="ask",
        )
        admission = await app.submit(session.id, "run", "Run command")
        await app.wait_idle()
        pending = await app.store.get_admission(admission.id, session.id)
        assert pending.status == "waiting_approval", pending.result
        approval = (await app.sessions.status(session.id))["approvals"][0]
        await app.task_control(session.id, "stop")
        row = await app.store.get_admission(admission.id, session.id)
        assert row.status == "stopped", row.result
        # A late approval cannot revive a stopped turn.
        with pytest.raises(DomainError):
            await app.approve(session.id, approval["id"], row.generation, "approve")
        status = await app.sessions.status(session.id)
        assert all(a["id"] != admission.id for a in status["approvals"])
    finally:
        await host.close()


async def test_stop_with_dispatched_effect_settles_unknown(tmp_path):
    model = BlockingModel(calls=[])
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("default")
        session = await app.create_session("create", "Unsafe stop", (), engine="standard")
        admission = await app.submit(session.id, "run", "Write something")
        await _wait_started(model)
        # Simulate an already-dispatched write whose outcome is unconfirmed.
        original = app.receipts.has_dispatched_effects

        async def unsafe(_claim):
            return True

        app.receipts.has_dispatched_effects = unsafe
        try:
            await app.task_control(session.id, "stop")
        finally:
            app.receipts.has_dispatched_effects = original
        await app.wait_idle()
        row = await app.store.get_admission(admission.id, session.id)
        assert row.status == "unknown", row.result
        # No partial message is synthesized for an unsafe stop.
        history = await app.store.history(session.id)
        assert not any(m.get("partial") for m in history)
    finally:
        await host.close()


async def test_stop_on_job_owned_session_is_rejected(tmp_path):
    model = BlockingModel(calls=[])
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("default")
        session = await app.create_session("create", "Owned", (), engine="standard")
        # Directly exercise the guard by monkeypatching the owner lookup to
        # simulate a job-managed session.
        async def owner(_):
            return {"job_id": "job-1"}

        original = app.jobs.ledger.owner
        app.jobs.ledger.owner = owner
        try:
            with pytest.raises(DomainError):
                await app.task_control(session.id, "stop")
        finally:
            app.jobs.ledger.owner = original
    finally:
        await host.close()
