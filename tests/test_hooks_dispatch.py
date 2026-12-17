"""Hooks are dispatched at the real ToolGateway execution boundary."""

import pytest

from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.hooks import HookDecision
from deep_harness.runtime.models import DiagnosticModel


@pytest.mark.asyncio
async def test_pre_tool_hook_denies_write_at_gateway(tmp_path):
    captured = []

    def block_writes(ctx):
        captured.append(ctx.tool_name)
        if ctx.tool_name == "write":
            return HookDecision.deny("policy: writes blocked")
        return HookDecision.allow()

    host = ProjectHost(tmp_path / "state", tmp_path, lambda scope: DiagnosticModel())
    try:
        app = await host.application("policy")
        app.hook_bus.enabled = True
        app.register_hook("PreToolUse", "block-writes", block_writes)
        session = await app.create_session(
            "create", "frozen", ("write",),
            permission_mode="full", full_access_acknowledged=True,
        )
        admission = await app.submit(session.id, "send", "/write blocked.txt hello")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        assert result.status == "completed"
        history = await app.store.history(session.id)
        tool_message = next(row for row in history if row["role"] == "tool")
        assert "hook_denied" in tool_message["content"]
        assert "policy: writes blocked" in tool_message["content"]
        assert "write" in captured
        assert not (tmp_path / "blocked.txt").exists()
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_post_tool_hook_observes_execution(tmp_path):
    seen = []
    host = ProjectHost(tmp_path / "state", tmp_path, lambda scope: DiagnosticModel())
    try:
        app = await host.application("observe")
        app.hook_bus.enabled = True

        def observe(ctx):
            seen.append((ctx.tool_name, ctx.payload["result_chars"]))
            return HookDecision.allow()

        app.register_hook("PostToolUse", "observe", observe)
        session = await app.create_session("create", "frozen", ("read",))
        (tmp_path / "note.txt").write_text("hello", encoding="utf-8")
        admission = await app.submit(session.id, "send", "/read note.txt")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        assert result.status == "completed"
        assert any(name == "read" for name, _ in seen)
    finally:
        await host.close()
