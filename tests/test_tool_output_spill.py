"""Oversized tool results spill to an artifact with a bounded model preview."""

import json

from deep_harness.application.tools import ToolGateway
from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import ToolCall
from deep_harness.runtime.models import DiagnosticModel


async def _gateway(tmp_path, monkeypatch, result):
    host = ProjectHost(
        tmp_path / "state",
        tmp_path,
        lambda _: DiagnosticModel(),
        upload_limit=8 * 1024 * 1024,
    )
    app = await host.application("one")
    session = await app.create_session("create", "tools", ("list_files",), permission_mode="auto")
    admission = await app.store.admit(
        session, principal="operator", submission_id="one", text="x"
    )
    claim = await app.executions.claim(session.id, app.owner)
    gateway = ToolGateway(
        app.scope, session, app.receipts, claim, artifacts=app.artifacts,
    )

    async def fake_invoke(name, arguments, key):
        return result

    monkeypatch.setattr(gateway, "_invoke", fake_invoke)
    return host, app, gateway, admission


async def test_oversized_json_tool_output_spills_and_keeps_structure(tmp_path, monkeypatch):
    payload = {
        "exit_code": 0,
        "files": [{"path": "a.py", "sha256": "abc"}],
        "stdout": "x" * 60_000,
    }
    host, app, gateway, admission = await _gateway(
        tmp_path, monkeypatch, json.dumps(payload)
    )
    try:
        result = await gateway.execute(ToolCall("call-1", "list_files", {"path": "."}))
        decoded = json.loads(result)
        assert decoded["exit_code"] == 0
        assert decoded["files"] == [{"path": "a.py", "sha256": "abc"}]
        assert "Output truncated" in decoded["stdout"]
        assert len(result.encode("utf-8")) < 32768 * 2
        stored = list(app.artifacts.root.iterdir())
        assert len(stored) == 1
        assert stored[0].read_text(encoding="utf-8") == json.dumps(payload)
    finally:
        await host.close()


async def test_oversized_plain_tool_output_spills_to_head_and_tail(tmp_path, monkeypatch):
    content = "HEAD" + "y" * 60_000 + "TAIL"
    host, app, gateway, admission = await _gateway(tmp_path, monkeypatch, content)
    try:
        result = await gateway.execute(ToolCall("call-2", "list_files", {"path": "."}))
        assert result.startswith("HEAD")
        assert result.endswith("TAIL")
        assert "saved as artifact" in result
        assert len(result) < 12_000
        assert len(list(app.artifacts.root.iterdir())) == 1
    finally:
        await host.close()
