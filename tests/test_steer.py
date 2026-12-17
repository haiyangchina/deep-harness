"""Steering injects a durable follow-up admission without mutating a live call."""

from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError
from deep_harness.runtime.models import DiagnosticModel


async def test_steer_queues_followup_admission(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path, lambda scope: DiagnosticModel())
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Base")
        admission = await app.steer(session.id, "steer-1", "Also check tests")
        assert admission.status == "queued"
        assert admission.text == "Also check tests"
        await app.wait_idle()
        history = await app.store.history(session.id)
        assert any(row["content"] == "Also check tests" for row in history)
    finally:
        await host.close()


async def test_steer_rejects_empty_text(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path, lambda scope: DiagnosticModel())
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Base")
        try:
            await app.steer(session.id, "steer-empty", "  ")
        except DomainError as exc:
            assert exc.code == "input_empty"
        else:
            raise AssertionError("empty steer must be rejected")
    finally:
        await host.close()
