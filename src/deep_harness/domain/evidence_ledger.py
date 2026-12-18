"""Compact evidence extraction for micro-compaction, independent of frameworks.

When tool output is compacted, raw text is often discarded and with it the
facts the agent established. An evidence ledger keeps a short, structured trace
(path:line, command exit codes, hit counts) that survives compaction while the
full transcript stays durable in the archive. This is a pure function over
project-shaped tool messages.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from deep_harness.domain.shell_contract import TERMINAL_TOOL

READ_TOOLS = frozenset({
    "read", "read_files", "search_files", "symbols", "code_navigation", "list_files",
})
ACTION_TOOLS = frozenset(
    {TERMINAL_TOOL, "edit", "write", "write_output", "apply_patch", "merge_delegations"}
)


@dataclass(frozen=True)
class EvidenceRow:
    tool: str
    text: str
    call_id: str = ""

    def render(self) -> str:
        suffix = f" [{self.call_id}]" if self.call_id else ""
        return f"- {self.tool}: {self.text}{suffix}"


def _compact_read(tool: str, payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    if tool == "search_files":
        matches = payload.get("matches") or []
        paths = []
        for match in matches[:6]:
            if isinstance(match, dict) and match.get("path"):
                paths.append(f"{match['path']}:{match.get('line', '?')}")
        total = len(matches)
        return f"{total} match(es)" + (f" at {', '.join(paths)}" if paths else "")
    if tool == "list_files":
        files = payload.get("files") or []
        dirs = payload.get("directories") or []
        return f"{len(files)} file(s), {len(dirs)} dir(s)" + (
            f" e.g. {', '.join(files[:4])}" if files else ""
        )
    if tool in {"read", "read_files"}:
        files = payload.get("files", [payload])
        rows = []
        for item in files[:6]:
            if not isinstance(item, dict) or not item.get("path"):
                continue
            first = item.get("first_line", item.get("offset", "?"))
            last = item.get("last_line", "?")
            sha = (item.get("sha256") or "")[:8]
            rows.append(f"{item['path']}:{first}-{last}" + (f" {sha}" if sha else ""))
        return ", ".join(rows) if rows else None
    if tool == "symbols":
        symbols = payload.get("symbols") or []
        return f"{len(symbols)} symbol(s)"
    return None


def _compact_action(tool: str, payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    if tool == TERMINAL_TOOL:
        exit_code = payload.get("exit_code")
        if isinstance(exit_code, int):
            return f"exit {exit_code}"
        return None
    files = payload.get("files", [payload])
    changed = []
    for item in files[:6]:
        if isinstance(item, dict) and item.get("path"):
            state = item.get("sha256") or item.get("status") or "observed"
            changed.append(f"{item['path']} ({str(state)[:8]})")
    return ", ".join(changed) if changed else None


def extract_evidence(messages: list[dict], *, limit_chars: int) -> str:
    """Return a compact, deduplicated evidence ledger bounded by ``limit_chars``."""
    rows: list[EvidenceRow] = []
    seen: set[str] = set()
    for message in reversed(messages):
        if message.get("role") != "tool":
            continue
        tool = message.get("name") or ""
        content = message.get("content", "")
        if not isinstance(content, str):
            continue
        try:
            payload = json.loads(content)
        except ValueError:
            continue
        if tool in READ_TOOLS:
            text = _compact_read(tool, payload)
        elif tool in ACTION_TOOLS:
            text = _compact_action(tool, payload)
        else:
            text = None
        if not text or text in seen:
            continue
        seen.add(text)
        rows.append(EvidenceRow(tool, text, str(message.get("tool_call_id", ""))))
        rendered = len("\n".join(row.render() for row in rows))
        if rendered >= limit_chars:
            break
    kept: list[str] = []
    used = 0
    for row in reversed(rows):
        line = row.render()
        if used + len(line) + 1 > limit_chars:
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept)
