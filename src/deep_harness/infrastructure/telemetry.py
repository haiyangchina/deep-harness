"""Derive OpenTelemetry-compatible traces from the durable event ledger.

The ledger is the authoritative record: model receipts, tool effects and
approval decisions are already written there. Deriving spans on read means no
instrumentation can alter execution, and a derived trace is byte-stable across
replays. The exporter is a port so offline tests need no collector.
"""

from dataclasses import dataclass

from deep_harness.domain.identity import fingerprint
from deep_harness.domain.telemetry import (
    ATTR_ADMISSION,
    ATTR_FINISH_REASONS,
    ATTR_OPERATION,
    ATTR_PROFILE,
    ATTR_REQUEST_MODEL,
    ATTR_SESSION,
    ATTR_SYSTEM,
    ATTR_TOOL_NAME,
    ATTR_USAGE_INPUT,
    ATTR_USAGE_OUTPUT,
    Span,
    SpanEvent,
    Trace,
    redact,
)


def _ns(event):
    """Best-effort nanosecond timestamp from an event's ``at`` payload sample."""
    payload = event.get("payload") or {}
    at = payload.get("at", event.get("at"))
    if isinstance(at, (int, float)) and at > 0:
        return int(at * 1_000_000_000)
    return 0


def _span_id(seed) -> str:
    return fingerprint(seed)[:16]


class TraceDeriver:
    """Build a :class:`Trace` from a sequence of ledger event rows.

    Events are grouped by ``admission_id`` in the payload. A root
    ``invoke_agent`` span owns ``chat`` spans (model.started) and
    ``execute_tool`` spans (tool.started → tool.completed/failed). Approval and
    compaction events attach to their admission as annotations.
    """

    def __init__(self, *, capture_content=False, profile_id=""):
        self.capture_content = capture_content
        self.profile_id = profile_id

    def derive(self, session_id: str, admission_id: str, events: list[dict]) -> Trace:
        trace_id = fingerprint({"session": session_id, "admission": admission_id})[:32]
        root_id = _span_id(("root", admission_id))
        base = {
            ATTR_SESSION: session_id,
            ATTR_ADMISSION: admission_id,
        }
        if self.profile_id:
            base[ATTR_PROFILE] = self.profile_id

        root_span = Span(
            span_id=root_id,
            name="invoke_agent",
            kind="invoke_agent",
            attributes={ATTR_OPERATION: "invoke_agent", **base},
        )
        spans = [root_span]
        chat_by_id: dict[str, int] = {}
        tool_by_id: dict[str, int] = {}
        annotations: list[SpanEvent] = []
        started = {}

        for event in events:
            payload = event.get("payload") or {}
            seq = event.get("seq") or 0
            kind = event.get("type") or ""
            safe = redact(payload, capture_content=self.capture_content) or {}
            meta = {key: value for key, value in safe.items() if value is not None}

            if kind == "model.started":
                message_id = payload.get("id", f"model:{seq}")
                identity = payload.get("identity") or {}
                attrs = {
                    ATTR_OPERATION: "chat",
                    **base,
                }
                if identity.get("provider"):
                    attrs[ATTR_SYSTEM] = identity["provider"]
                if identity.get("name"):
                    attrs[ATTR_REQUEST_MODEL] = identity["name"]
                span = Span(
                    span_id=_span_id(("chat", admission_id, message_id)),
                    name="chat",
                    kind="chat",
                    start_ns=_ns(event),
                    attributes=attrs,
                    parent_id=root_id,
                )
                chat_by_id[message_id] = len(spans)
                spans.append(span)
                started[("chat", message_id)] = _ns(event)

            elif kind in {"tool.started", "tool.completed", "tool.failed"}:
                effect_id = payload.get("effect_id", payload.get("id", f"tool:{seq}"))
                tool_name = payload.get("tool", "unknown")
                span_id = _span_id(("tool", admission_id, effect_id))
                tool_index = tool_by_id.get(effect_id)
                span = spans[tool_index] if tool_index is not None else None
                if span is None:
                    span = Span(
                        span_id=span_id,
                        name=f"execute_tool {tool_name}",
                        kind="execute_tool",
                        start_ns=_ns(event),
                        attributes={
                            ATTR_OPERATION: "execute_tool",
                            ATTR_TOOL_NAME: tool_name,
                            **base,
                        },
                        parent_id=root_id,
                    )
                    tool_by_id[effect_id] = len(spans)
                    spans.append(span)
                    started[("tool", effect_id)] = _ns(event)
                if kind == "tool.completed":
                    elapsed = payload.get("elapsed_ms")
                    begin = started.get(("tool", effect_id), 0)
                    end = _ns(event)
                    if elapsed is not None:
                        end = begin + int(float(elapsed) * 1_000_000)
                    spans[tool_by_id[effect_id]] = _replace_span(span, end_ns=end)
                elif kind == "tool.failed":
                    spans[tool_by_id[effect_id]] = _replace_span(
                        span,
                        end_ns=_ns(event) or started.get(("tool", effect_id), 0),
                        status="error",
                        attributes={
                            **span.attributes,
                            "error_code": payload.get("error_code", "unknown"),
                        },
                    )

            elif kind == "message.committed":
                message_id = payload.get("id", "")
                chat_index = chat_by_id.get(message_id)
                span = spans[chat_index] if chat_index is not None else None
                usage = payload.get("usage") or {}
                if usage:
                    if span is None:
                        span = Span(
                            span_id=_span_id(("chat", admission_id, message_id)),
                            name="chat",
                            kind="chat",
                            attributes={ATTR_OPERATION: "chat", **base},
                            parent_id=root_id,
                        )
                        chat_by_id[message_id] = len(spans)
                        spans.append(span)
                    attrs = dict(span.attributes)
                    if usage.get("input_tokens") is not None:
                        attrs[ATTR_USAGE_INPUT] = usage["input_tokens"]
                    if usage.get("output_tokens") is not None:
                        attrs[ATTR_USAGE_OUTPUT] = usage["output_tokens"]
                    if usage.get("finish_reasons"):
                        attrs[ATTR_FINISH_REASONS] = usage["finish_reasons"]
                    begin = started.get(("chat", message_id), 0)
                    spans[chat_by_id[message_id]] = _replace_span(
                        span, end_ns=_ns(event) or begin, attributes=attrs
                    )

            elif kind in {
                "interaction.open", "interaction.resolved", "context.compacted",
                "approval.reused", "approval.exempt", "approval.dispatched",
            }:
                annotations.append(SpanEvent(name=kind, seq=seq, attributes=meta))

        root_span = _replace_span(root_span, events=tuple(annotations))
        spans[0] = root_span
        return Trace(
            trace_id=trace_id,
            session_id=session_id,
            admission_id=admission_id,
            spans=tuple(spans),
        )


def _replace_span(span: Span, **changes) -> Span:
    values = {
        "span_id": span.span_id,
        "name": span.name,
        "kind": span.kind,
        "start_ns": span.start_ns,
        "end_ns": span.end_ns,
        "attributes": span.attributes,
        "events": span.events,
        "parent_id": span.parent_id,
        "status": span.status,
    }
    values.update(changes)
    return Span(**values)


class SpanExporter:
    """Port for exporting a derived trace. Implementations must not raise into
    the request path; callers treat telemetry as best-effort."""

    def export(self, trace: Trace) -> None:  # pragma: no cover - interface
        raise NotImplementedError


@dataclass
class InMemoryExporter(SpanExporter):
    """Collects traces for inspection and tests."""

    traces: list[Trace] | None = None

    def __post_init__(self):
        if self.traces is None:
            self.traces = []

    def export(self, trace: Trace) -> None:
        self.traces.append(trace)


class JsonLinesExporter(SpanExporter):
    """Append-only local exporter; one JSON object per trace."""

    def __init__(self, path):
        self.path = path

    def export(self, trace: Trace) -> None:
        import json

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(trace.as_dict(), ensure_ascii=False) + "\n")


class TelemetryService:
    """Coordinates event reading, trace derivation and export."""

    def __init__(self, store, *, capture_content=False, profile_id="", exporter=None):
        self.store = store
        self.deriver = TraceDeriver(capture_content=capture_content, profile_id=profile_id)
        self.exporter = exporter

    async def trace(self, session_id: str, admission_id: str) -> Trace:
        events = await self.store.event_history(session_id, run_id=admission_id)
        trace = self.deriver.derive(session_id, admission_id, events)
        if self.exporter is not None:
            try:
                self.exporter.export(trace)
            except Exception:  # telemetry must never affect the control path
                pass
        return trace
