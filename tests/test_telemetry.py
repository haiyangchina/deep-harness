"""Read-side telemetry derived from the audited event ledger."""

from deep_harness.domain.telemetry import parse_traceparent, traceparent
from deep_harness.infrastructure.telemetry import TraceDeriver


def _event(seq, kind, payload):
    return {"seq": seq, "type": kind, "payload": payload}


def test_trace_builds_root_chat_and_tool_spans():
    events = [
        _event(1, "model.started", {"id": "a1:0", "admission_id": "a1",
                                     "identity": {"provider": "ollama", "name": "qwen3.5:9b"},
                                     "at": 100.0}),
        _event(2, "tool.started", {
            "admission_id": "a1", "effect_id": "e1", "tool": "read_files", "at": 101.0,
        }),
        _event(3, "tool.completed", {
            "admission_id": "a1", "effect_id": "e1", "tool": "read_files",
            "elapsed_ms": 250, "at": 101.25,
        }),
        _event(4, "message.committed", {"id": "a1:0", "admission_id": "a1",
                                        "usage": {"input_tokens": 100, "output_tokens": 20},
                                        "at": 102.0}),
        _event(5, "interaction.open", {"id": "i1", "admission_id": "a1", "seq": 5}),
    ]
    trace = TraceDeriver(profile_id="p1").derive("s1", "a1", events)
    assert len(trace.trace_id) == 32
    assert trace.spans[0].name == "invoke_agent"
    chat = [s for s in trace.spans if s.kind == "chat"][0]
    assert chat.attributes["gen_ai.system"] == "ollama"
    assert chat.attributes["gen_ai.request.model"] == "qwen3.5:9b"
    assert chat.attributes["gen_ai.usage.input_tokens"] == 100
    assert chat.start_ns == 100_000_000_000
    assert chat.end_ns == 102_000_000_000
    tool = [s for s in trace.spans if s.kind == "execute_tool"][0]
    assert tool.status == "ok"
    assert tool.end_ns - tool.start_ns == 250_000_000
    assert any(e.name == "interaction.open" for e in trace.spans[0].events)


def test_failed_tool_is_error_span():
    events = [
        {
            "seq": 1, "type": "tool.started",
            "payload": {"effect_id": "e1", "tool": "terminal", "at": 1.0},
        },
        {
            "seq": 2, "type": "tool.failed",
            "payload": {"effect_id": "e1", "tool": "terminal", "error_code": "denied", "at": 1.1},
        },
    ]
    trace = TraceDeriver().derive("s", "a", events)
    tool = [s for s in trace.spans if s.kind == "execute_tool"][0]
    assert tool.status == "error"
    assert tool.attributes["error_code"] == "denied"


def test_trace_is_deterministic():
    events = [{"seq": 1, "type": "model.started", "payload": {"id": "m1", "at": 1.0}}]
    first = TraceDeriver().derive("s", "a", events).as_dict()
    second = TraceDeriver().derive("s", "a", events).as_dict()
    assert first == second


def test_content_not_captured_by_default():
    events = [
        {
            "seq": 1,
            "type": "interaction.open",
            "payload": {"id": "i1", "proposal": {"command": "rm -rf"}, "at": 1.0},
        }
    ]
    trace = TraceDeriver(capture_content=False).derive("s", "a", events)
    event = trace.spans[0].events[0]
    assert event.attributes.get("proposal") is None


def test_secret_values_redacted_when_capture_enabled():
    events = [
        {
            "seq": 1,
            "type": "interaction.open",
            "payload": {"api_key": "sk-abcdef", "safe": "hello", "at": 1.0},
        }
    ]
    trace = TraceDeriver(capture_content=True).derive("s", "a", events)
    attrs = trace.spans[0].events[0].attributes
    assert attrs["api_key"] == "[REDACTED]"
    assert attrs["safe"] == "hello"


def test_traceparent_roundtrip():
    value = traceparent("a" * 32, "b" * 16)
    assert value == "00-" + "a" * 32 + "-" + "b" * 16 + "-00"
    parsed = parse_traceparent(value)
    assert parsed["trace_id"] == "a" * 32
    assert parsed["parent_id"] == "b" * 16
    assert parse_traceparent("garbage") is None


def test_default_telemetry_settings_are_safe():
    from deep_harness.application.config import TelemetrySettings

    settings = TelemetrySettings()
    assert settings.enabled is False
    assert settings.capture_content is False
