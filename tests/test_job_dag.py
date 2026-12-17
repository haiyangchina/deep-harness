"""Explicit job dependency DAG validation and readiness."""

import json

import pytest
from pydantic import ValidationError

from deep_harness.application.jobs import CreateJob
from deep_harness.bootstrap import ProjectHost
from deep_harness.runtime.models import DiagnosticModel


def _stage(title, **extra):
    return {"title": title, "goal": "Do stage", "acceptance": "Report evidence", **extra}


def test_depends_on_rejects_self_cycle_and_out_of_range():
    with pytest.raises(ValidationError):
        CreateJob(
            request_id="r",
            goal="g",
            stages=[_stage("a", depends_on=[0])],
        )
    with pytest.raises(ValidationError):
        CreateJob(
            request_id="r",
            goal="g",
            stages=[_stage("a", depends_on=[9])],
        )
    with pytest.raises(ValidationError):
        CreateJob(
            request_id="r",
            goal="g",
            stages=[
                _stage("a", depends_on=[1]),
                _stage("b", depends_on=[0]),
            ],
        )


class DagModel(DiagnosticModel):
    def __init__(self):
        self.finished = []

    async def complete(self, prompt, messages, tools):
        last = messages[-1]
        title = None
        if last["role"] == "user":
            title = next(
                (name for name in ("zero", "one", "two") if f"Stage: {name}" in last["content"]),
                None,
            )
            self.finished.append(title)
        return {
            "role": "assistant",
            "content": json.dumps(
                {
                    "status": "complete",
                    "summary": "stage evidence",
                    "artifacts": ["artifact:" + (title or "final")],
                    "next_step": None,
                }
            ),
        }


async def test_dag_stage_runs_after_declared_dependencies(tmp_path):
    model = DagModel()
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: model)
    try:
        app = await host.application("jobs")
        job = await app.create_job(
            CreateJob(
                request_id="dag",
                goal="Run an explicit dependency graph",
                stages=[
                    _stage("zero", read_only=True, group=0),
                    _stage("one", read_only=True, group=0, depends_on=[0]),
                    _stage("two", read_only=True, group=0, depends_on=[0, 1]),
                ],
                parallelism=2,
            )
        )
        await app.wait_idle()
        done = await app.jobs.detail(job["id"])
        assert done["status"] == "completed"
        assert all(stage["verified"] for stage in done["stages"])
        assert set(model.finished) == {"zero", "one", "two"}
        assert done["stages"][2]["session_id"] is not None
    finally:
        await host.close()
