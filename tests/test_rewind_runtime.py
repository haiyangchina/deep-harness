"""Rewind is wired to admitted writes and survives a ledger reload."""

import pytest

from deep_harness.application.rewind import RewindLedger
from deep_harness.bootstrap import ProjectHost
from deep_harness.runtime.models import DiagnosticModel


@pytest.mark.asyncio
async def test_write_captures_snapshot_and_rewind_restores(tmp_path):
    target = tmp_path / "notes.txt"
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: DiagnosticModel())
    try:
        app = await host.application("rewind")
        session = await app.create_session(
            "create", "frozen", ("write",),
            permission_mode="full", full_access_acknowledged=True,
        )
        admission = await app.submit(session.id, "send", "/write notes.txt created")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        assert result.status == "completed"
        assert target.read_text(encoding="utf-8") == "created"

        history = app.rewind_history()
        assert any(item["admission_id"] == admission.id for item in history)

        restored = app.rewind(admission.id)
        assert "notes.txt" in restored
        # The file did not exist before the write, so rewind removes it.
        assert not target.exists()
    finally:
        await host.close()


def test_rewind_ledger_persists_across_reload(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "a.txt"
    target.write_text("v1", encoding="utf-8")
    store_dir = tmp_path / "state" / "rewind"

    ledger = RewindLedger(workspace, store_dir)
    ledger.capture("adm-1", ["a.txt"])
    target.write_text("v2", encoding="utf-8")

    reloaded = RewindLedger(workspace, store_dir)
    assert reloaded.get("adm-1") is not None
    assert "a.txt" in reloaded.rewind("adm-1")
    assert target.read_text(encoding="utf-8") == "v1"
