"""Tests for explicit runtime state, file rewind and structured memory."""

from deep_harness.application.rewind import RewindLedger
from deep_harness.domain.models import DomainError
from deep_harness.domain.session_memory import derive_memory
from deep_harness.runtime.state import RuntimeState


def test_runtime_state_tracks_finalization_and_prefix():
    state = RuntimeState()
    assert state.observe_prefix("abc") is True
    assert state.observe_prefix("abc") is False
    state.mark_finalizing("loop")
    assert state.finalization_attempted and state.finalization_reason == "loop"
    data = state.as_dict()
    assert "cache_prefix_fingerprint" in data


def test_runtime_state_from_graph_defaults():
    state = RuntimeState.from_graph({"step": 3, "tool_count": 2, "finalizing": True})
    assert state.step == 3
    assert state.tool_count == 2
    assert state.finalization_attempted


def test_rewind_restores_file_bytes(tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("original", encoding="utf-8")
    ledger = RewindLedger(tmp_path)
    snapshot = ledger.capture("adm-1", ["notes.txt"])
    assert snapshot.files["notes.txt"].sha256

    target.write_text("modified", encoding="utf-8")
    restored = ledger.rewind("adm-1")
    assert restored == ["notes.txt"]
    assert target.read_text(encoding="utf-8") == "original"


def test_rewind_handles_new_file(tmp_path):
    ledger = RewindLedger(tmp_path)
    ledger.capture("adm-2", ["created.txt"])
    (tmp_path / "created.txt").write_text("new", encoding="utf-8")
    restored = ledger.rewind("adm-2")
    assert restored == ["created.txt"]
    assert not (tmp_path / "created.txt").exists()


def test_rewind_rejects_path_escape(tmp_path):
    ledger = RewindLedger(tmp_path)
    try:
        ledger.capture("adm-3", ["../outside.txt"])
    except DomainError as exc:
        assert exc.code == "path_denied"
    else:
        raise AssertionError("Expected path_denied")


def test_rewind_missing_snapshot(tmp_path):
    ledger = RewindLedger(tmp_path)
    try:
        ledger.rewind("nope")
    except DomainError as exc:
        assert exc.code == "rewind_missing"
    else:
        raise AssertionError("Expected rewind_missing")


def test_session_memory_derives_files_and_errors():
    events = [
        {"type": "admission.submitted", "payload": {"text": "fix the bug"}},
        {"type": "tool.completed", "payload": {"tool_name": "read", "path": "src/a.py"}},
        {"type": "tool.failed", "payload": {"error": "command failed"}},
        {"type": "admission.completed", "payload": {}},
    ]
    memory = derive_memory(events, title="Fix session")
    assert memory.state == "completed"
    assert "src/a.py" in memory.files
    assert any("command failed" in item for item in memory.errors)
    rendered = memory.render()
    assert "## Files and functions" in rendered
    assert "## Work log" in rendered


def test_session_memory_empty_is_honest():
    memory = derive_memory([])
    assert memory.files == []
    assert memory.state == "in progress"
    assert "Files and functions" not in memory.render()
