"""Context API view, manual compaction and task view endpoints."""

import json

from deep_harness.bootstrap import ProjectHost
from deep_harness.runtime.models import DiagnosticModel


class AnswerModel(DiagnosticModel):
    def __init__(self):
        self.calls = 0

    async def complete(self, prompt, messages, tools):
        self.calls += 1
        return {
            "role": "assistant",
            "content": json.dumps(
                {
                    "summary": "answer",
                    "evidence": [],
                    "changes": [],
                    "tests": [],
                    "limitations": [],
                }
            ),
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        }


async def test_context_view_compact_and_task_view(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: AnswerModel())
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Context API", engine="standard")
        view = await app.context_view(session.id)
        assert view["policy_version"] == "kernel-v3"
        assert view["revision"] == 0
        assert view["level"] == "L0"
        assert view["tokens"]["projected_total_tokens"] >= 0
        assert view["cache"]["observations"] == 0
        assert view["pending_handoff"] is None
        assert await app.task_view(session.id) is None

        for ordinal in range(2):
            admission = await app.submit(
                session.id, f"turn-{ordinal}", f"message {ordinal}"
            )
            await app.wait_idle()
            saved = await app.store.get_admission(admission.id, session.id)
            assert saved.status == "completed"

        before = await app.context_view(session.id)
        assert before["revision"] >= 0
        compacted = await app.compact_session(session.id, "soft")
        assert compacted["revision"] >= before["revision"]
        assert compacted["level"] in {"L0", "L1", "L2", "L3", "L4"}
        events = await app.store.event_history(session.id)
        assert any(event["type"] == "context.compacted" for event in events)
        reset = await app.compact_session(session.id, "reset")
        assert reset["revision"] > compacted["revision"]
        events = await app.store.event_history(session.id)
        assert any(event["type"] == "context.reset" for event in events)
    finally:
        await host.close()
