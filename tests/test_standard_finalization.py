"""Integration tests for graceful finalization in the Standard engine."""

from deep_harness.bootstrap import ProjectHost
from deep_harness.runtime.models import DiagnosticModel


class LoopingModel(DiagnosticModel):
    """Keeps issuing the same list_files call while tools are available."""

    def __init__(self):
        self.calls = 0

    async def complete(self, prompt, messages, tools):
        self.calls += 1
        if not tools:
            return {"role": "assistant", "content": "Final answer from available evidence."}
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": f"list-{self.calls}",
                "name": "list_files",
                "args": {"path": ".", "recursive": False},
            }],
        }


async def _send(app, session, sid, text):
    admission = await app.submit(session.id, sid, text)
    await app.wait_idle()
    return await app.store.get_admission(admission.id, session.id)


async def test_repeated_listing_finalizes_with_completed_status(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEP_HARNESS_SERVER_CONFIG", "")
    model = LoopingModel()
    host = ProjectHost(tmp_path / "state", tmp_path, lambda scope: model)
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Finalization", ("list_files",))
        result = await _send(app, session, "send", "list everything repeatedly")
        assert result.status == "completed", result.result
        assert "Final answer" in (result.result or "")
        assert model.calls >= 3
    finally:
        await host.close()


async def test_normal_answer_does_not_enter_finalization(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEP_HARNESS_SERVER_CONFIG", "")
    host = ProjectHost(tmp_path / "state", tmp_path)
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Normal")
        result = await _send(app, session, "send", "hello")
        assert result.status == "completed"
        assert "Offline diagnostic" in (result.result or "")
    finally:
        await host.close()
