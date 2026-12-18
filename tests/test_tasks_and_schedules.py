"""Task ledger, Stop Gate and host schedule loop contracts."""

import json
import time as _time
from types import SimpleNamespace

import pytest
from sqlalchemy import update as sql_update

from deep_harness.application.config import StopGateSettings
from deep_harness.application.tasks import TaskService
from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError
from deep_harness.infrastructure import schema as s
from deep_harness.runtime.models import DiagnosticModel
from deep_harness.runtime.stop_gate import StopGate


class EchoModel(DiagnosticModel):
    def __init__(self):
        self.requests = []

    async def complete(self, prompt, messages, tools):
        self.requests.append(messages)
        return {
            "role": "assistant",
            "content": json.dumps(
                {
                    "summary": "done",
                    "evidence": [],
                    "changes": [],
                    "tests": [],
                    "limitations": [],
                }
            ),
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        }


@pytest.fixture
async def profile(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: EchoModel())
    try:
        app = await host.application("one")
        yield app
    finally:
        await host.close()


def _claim(session_id):
    return SimpleNamespace(
        admission=SimpleNamespace(id="operator-task", session_id=session_id, generation=0),
        assertable=False,
    )


def _plan_args(**overrides):
    values = {
        "action": "set_plan",
        "steps": [{"id": "work", "title": "Implement"}],
        "goal": None,
        "acceptance": [],
        "step_id": None,
        "status": None,
        "title": None,
        "blocker": None,
        "expected_revision": None,
        "evidence_refs": [],
        "depends_on": [],
        "requires_evidence": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def test_task_plan_create_update_and_evidence_requirement(profile):
    session = await profile.create_session("create", "Task test", tools=("task_plan",))
    service = TaskService(profile.store)
    claim = _claim(session.id)
    created = await service.handle_tool(
        claim,
        session,
        _plan_args(
            steps=[{"id": "s1", "title": "Inspect"}, {"id": "s2", "title": "Patch"}],
            goal="Ship a fix",
            acceptance=["Tests pass"],
        ),
    )
    assert created["revision"] == 0
    assert [step["id"] for step in created["plan"]] == ["s1", "s2"]
    task = await service.get_for_session(session.id)
    with pytest.raises(DomainError) as error:
        await service.update_task(
            task["task_id"],
            {"action": "update_step", "step_id": "s1", "status": "done"},
        )
    assert error.value.code == "task_evidence_missing"
    updated = await service.update_task(
        task["task_id"],
        {
            "action": "update_step",
            "step_id": "s1",
            "status": "done",
            "evidence_refs": ["file:README.md"],
        },
    )
    assert updated["plan"][0]["status"] == "done"
    assert updated["plan"][0]["evidence_refs"] == ["file:README.md"]


async def test_stop_gate_blocks_open_steps_and_missing_verification(profile):
    session = await profile.create_session("create", "Stop gate", tools=("task_plan",))
    service = TaskService(profile.store)
    await service.handle_tool(_claim(session.id), session, _plan_args())
    runtime = SimpleNamespace(
        session=session,
        store=profile.store,
        executions=None,
        receipts=None,
        claim=_claim(session.id),
        stop_gate_settings=StopGateSettings(),
        job_id=None,
        verification_command="pytest -q",
    )
    gate = await StopGate().evaluate(runtime, [], answer="done")
    assert not gate.ok
    assert any(item.startswith("step_open:work") for item in gate.missing)
    assert any(item.startswith("verification:not_run") for item in gate.missing)
    assert "Stop Gate rejected completion" in gate.feedback

    runtime.stop_gate_settings = StopGateSettings(enabled=False)
    assert (await StopGate().evaluate(runtime, [], answer="done")).ok


async def test_stop_gate_verification_requires_fresh_successful_receipt():
    messages = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "name": "terminal", "args": {"command": "pytest -q"}}],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "name": "terminal",
            "content": json.dumps({"exit_code": 0}),
        },
    ]

    class Receipts:
        def __init__(self, receipt):
            self.receipt = receipt

        async def latest_verification(self, claim, command):
            return self.receipt

    runtime = SimpleNamespace(
        session=SimpleNamespace(id="s1"),
        store=None,
        executions=None,
        receipts=Receipts(None),
        claim=SimpleNamespace(admission=SimpleNamespace(id="a1")),
        stop_gate_settings=StopGateSettings(),
        job_id="job-1",
        verification_command="pytest -q",
    )
    assert (await StopGate().evaluate(runtime, messages, answer="done")).ok
    runtime.receipts = Receipts({"exit_code": 1, "command": "pytest -q"})
    failed = await StopGate().evaluate(runtime, messages, answer="done")
    assert not failed.ok and "verification:failed" in failed.missing


async def test_schedule_fires_once_and_records_skip(profile):
    session = await profile.create_session("create", "Scheduled", engine="standard")
    service = profile.schedules
    schedule = await service.create(
        {
            "target_type": "session",
            "target_id": session.id,
            "text": "status",
            "spec": {"interval_seconds": 60, "anchor_epoch": 1000},
        }
    )
    async with profile.store.transaction() as conn:
        await conn.execute(
            sql_update(s.schedules)
            .where(s.schedules.c.id == schedule["id"])
            .values(next_fire=1000)
        )
    first = await service.tick(now=1000)
    assert first and first[0]["status"] == "fired"
    assert first[0]["submission_key"].startswith("schedule:")
    again = await service.tick(now=1000)
    assert again == []
    await profile.wait_idle()
    status = await profile.sessions.status(session.id)
    assert status["latest_admission"] is not None

    # Due while target is active -> overlap skip without another admission.
    async with profile.store.transaction() as conn:
        await conn.execute(
            sql_update(s.schedules)
            .where(s.schedules.c.id == schedule["id"])
            .values(next_fire=_time.time() - 5)
        )
    original_status = profile.store.session_status

    async def busy(session_id, principal):
        return {"active_admissions": [{"id": "busy"}]}

    profile.store.session_status = busy  # type: ignore[method-assign]
    overlap = await service.tick()
    assert overlap and overlap[0]["status"] == "skipped"
    assert overlap[0]["reason"] == "overlap"
    profile.store.session_status = original_status  # type: ignore[method-assign]

    # Missed interval beyond one period with catch_up=skip records an event.
    async with profile.store.transaction() as conn:
        await conn.execute(
            sql_update(s.schedules)
            .where(s.schedules.c.id == schedule["id"])
            .values(next_fire=_time.time() - 180)
        )
    skipped = await service.tick()
    assert skipped and skipped[0]["status"] == "skipped"
    assert skipped[0]["reason"] == "missed"
    events = await profile.store.event_history(session.id)
    assert any(event["type"] == "schedule.skipped" for event in events)


async def test_schedule_validation_errors(profile):
    with pytest.raises(DomainError):
        await profile.schedules.create({"target_type": "session", "target_id": "missing"})
    session = await profile.create_session("create", "Schedule validation")
    with pytest.raises(DomainError):
        await profile.schedules.create(
            {
                "target_type": "session",
                "target_id": session.id,
                "text": "status",
                "spec": {"interval_seconds": 0},
            }
        )
    created = await profile.schedules.create(
        {
            "target_type": "session",
            "target_id": session.id,
            "text": "status",
            "spec": {"interval_seconds": 30, "anchor_epoch": 1000},
        }
    )
    assert await profile.schedules.delete(created["id"]) == {"deleted": created["id"]}
    with pytest.raises(DomainError):
        await profile.schedules.delete(created["id"])
