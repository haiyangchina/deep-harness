"""Structured session memory derived from durable events.

Long-running agent sessions benefit from a compact, human-readable memory that
captures state, files and functions, errors and corrections, and a work log.
This module derives such a memory from already-durable events; it never invents
facts and marks sections empty when no evidence exists.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SessionMemory:
    title: str = ""
    state: str = ""
    files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    corrections: list[str] = field(default_factory=list)
    work_log: list[str] = field(default_factory=list)

    def render(self, *, max_chars: int = 6000) -> str:
        sections = [
            ("Session", [self.title] if self.title else []),
            ("Current state", [self.state] if self.state else []),
            ("Files and functions", self.files),
            ("Errors", self.errors),
            ("Corrections", self.corrections),
            ("Work log", self.work_log),
        ]
        lines: list[str] = []
        for heading, items in sections:
            if not items:
                continue
            lines.append(f"## {heading}")
            lines.extend(f"- {item}" for item in items)
            lines.append("")
        text = "\n".join(lines).strip()
        if len(text) > max_chars:
            return text[:max_chars] + "\n[... memory truncated ...]"
        return text


def derive_memory(events: list[dict], *, title: str = "") -> SessionMemory:
    """Build a SessionMemory from event records without inventing details."""
    memory = SessionMemory(title=title)
    files: set[str] = set()
    for event in events:
        kind = event.get("type", "")
        payload = event.get("payload") or {}
        if kind in {"tool.completed", "coding.command_output"}:
            for path in _extract_paths(payload):
                files.add(path)
        if kind == "tool.failed":
            detail = str(payload.get("error") or payload.get("reason") or "tool failed")
            if detail not in memory.errors:
                memory.errors.append(detail[:300])
        if kind == "model.completed" and payload.get("correction"):
            memory.corrections.append(str(payload["correction"])[:300])
        if kind in {"admission.submitted", "model.started", "tool.completed"}:
            label = _work_label(kind, payload)
            if label:
                memory.work_log.append(label[:300])
    memory.files = sorted(files)
    completed = any(event.get("type") == "admission.completed" for event in events)
    memory.state = "completed" if completed else "in progress"
    return memory


def _extract_paths(payload: dict) -> list[str]:
    result: list[str] = []
    value = payload.get("path") or payload.get("files")
    if isinstance(value, str):
        result.append(value)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict) and item.get("path"):
                result.append(str(item["path"]))
    return result


def _work_label(kind: str, payload: dict) -> str:
    if kind == "admission.submitted":
        text = payload.get("text")
        return f"requested: {str(text)[:120]}" if text else ""
    name = payload.get("tool_name") or payload.get("name")
    return f"{kind}: {name}" if name else ""
