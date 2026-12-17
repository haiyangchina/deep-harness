"""Framework-independent observability value types.

A trace is derived from the already-durable event ledger. Nothing here imports
OpenTelemetry or any transport; semantic-convention attribute names are plain
strings so the domain stays independent of every framework (see AGENTS.md).

Content capture is opt-in and always redacted. By default only metadata —
names, counts, durations and token usage — is recorded.
"""

from dataclasses import dataclass, field
from typing import Literal

SpanKind = Literal["invoke_agent", "chat", "execute_tool", "compaction", "approval"]

# OpenTelemetry GenAI semantic conventions (stable attribute names). Kept as
# constants so exporters and tests agree on one spelling. Pin the convention
# version in [telemetry] and treat upgrades as a planned migration.
ATTR_OPERATION = "gen_ai.operation.name"
ATTR_SYSTEM = "gen_ai.system"
ATTR_REQUEST_MODEL = "gen_ai.request.model"
ATTR_RESPONSE_MODEL = "gen_ai.response.model"
ATTR_USAGE_INPUT = "gen_ai.usage.input_tokens"
ATTR_USAGE_OUTPUT = "gen_ai.usage.output_tokens"
ATTR_TOOL_NAME = "gen_ai.tool.name"
ATTR_FINISH_REASONS = "gen_ai.response.finish_reasons"
ATTR_SESSION = "deep_harness.session.id"
ATTR_ADMISSION = "deep_harness.admission.id"
ATTR_PROFILE = "deep_harness.profile.id"
ATTR_REVISION = "deep_harness.snapshot.revision"


@dataclass(frozen=True)
class SpanEvent:
    """A point-in-time annotation attached to a span."""

    name: str
    seq: int
    attributes: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Span:
    """One unit of work in a trace.

    ``span_id``/``parent_id`` are derived deterministically from the event that
    produced them so replay yields byte-identical traces. ``start_ns``/``end_ns``
    are best-effort: the ledger records wall time only on some events, so a span
    may carry ``0`` when no clock sample exists. Consumers must not assume a
    nonzero duration.
    """

    span_id: str
    name: str
    kind: SpanKind
    start_ns: int = 0
    end_ns: int = 0
    attributes: dict = field(default_factory=dict)
    events: tuple[SpanEvent, ...] = ()
    parent_id: str | None = None
    status: Literal["ok", "error"] = "ok"


@dataclass(frozen=True)
class Trace:
    """A span tree for one admission, ordered by the source event sequence."""

    trace_id: str
    session_id: str
    admission_id: str
    spans: tuple[Span, ...] = ()

    def as_dict(self) -> dict:
        return {
            "trace_id": self.trace_id,
            "session_id": self.session_id,
            "admission_id": self.admission_id,
            "spans": [
                {
                    "span_id": span.span_id,
                    "parent_id": span.parent_id,
                    "name": span.name,
                    "kind": span.kind,
                    "start_ns": span.start_ns,
                    "end_ns": span.end_ns,
                    "status": span.status,
                    "attributes": dict(span.attributes),
                    "events": [
                        {"name": e.name, "seq": e.seq, "attributes": dict(e.attributes)}
                        for e in span.events
                    ],
                }
                for span in self.spans
            ],
        }


# Keys whose values must never be exported even when content capture is on.
SECRET_KEY_PARTS = ("secret", "token", "password", "credential", "authorization", "api_key")
# Fixed-length opaque identifiers that look like secrets.
SECRET_VALUE_PREFIXES = ("sk-", "ghp_", "gho_", "AKIA", "xoxb-")


def redact(value, *, capture_content: bool):
    """Return a safe copy of an attribute value for export.

    With ``capture_content=False`` (the default) only scalar metadata survives;
    strings are dropped entirely. With capture on, strings are kept but secret
    keys and obvious credential values are scrubbed. Nested mappings/lists are
    traversed recursively.
    """
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(part in lowered for part in SECRET_KEY_PARTS):
                result[key] = "[REDACTED]"
                continue
            cleaned = redact(item, capture_content=capture_content)
            # With content capture off, strings carry no metadata value; drop
            # them (and now-empty containers) instead of emitting null shells.
            if cleaned is None:
                continue
            if isinstance(cleaned, (dict, list)) and not cleaned:
                continue
            result[key] = cleaned
        return result
    if isinstance(value, (list, tuple)):
        cleaned = [redact(item, capture_content=capture_content) for item in value]
        return [item for item in cleaned if item is not None]
    if isinstance(value, str):
        if not capture_content:
            return None
        if any(value.lstrip().startswith(prefix) for prefix in SECRET_VALUE_PREFIXES):
            return "[REDACTED]"
        return value
    return value


def traceparent(trace_id: str, span_id: str) -> str:
    """Build a W3C Trace Context ``traceparent`` header.

    ``trace_id``/``span_id`` are 32/16 hex characters from :func:`fingerprint`.
    The sampled flag is fixed to ``00``: a derived trace is diagnostic context,
    not a live sampling decision.
    """
    if len(trace_id) != 32 or any(c not in "0123456789abcdef" for c in trace_id):
        raise ValueError("trace_id must be 32 lowercase hex characters")
    if len(span_id) != 16 or any(c not in "0123456789abcdef" for c in span_id):
        raise ValueError("span_id must be 16 lowercase hex characters")
    return f"00-{trace_id}-{span_id}-00"


def parse_traceparent(header: str) -> dict | None:
    """Parse a W3C ``traceparent`` header; return None when malformed."""
    parts = header.strip().split("-")
    if len(parts) != 4 or parts[0] != "00":
        return None
    version, trace_id, span_id, flags = parts
    if len(trace_id) != 32 or len(span_id) != 16:
        return None
    if any(c not in "0123456789abcdef" for c in trace_id + span_id) or len(flags) != 2:
        return None
    return {"version": version, "trace_id": trace_id, "parent_id": span_id, "flags": flags}
