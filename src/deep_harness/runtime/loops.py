"""Generalized agent-loop detection shared by both engines.

The original detectors were scattered: repeated-bash only in the tool gateway,
exploration exhaustion only in the focused coding branch of the Deep guard.
Standard sessions had none, which is why a repeated ``list_files`` loop could
burn the entire token budget. This module provides pure detectors over the
project's dict-shaped message format plus a normalized adapter for LangChain
messages, so both engines can call the same functions.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from deep_harness.domain.identity import fingerprint
from deep_harness.domain.shell_contract import TERMINAL_TOOL


@dataclass(frozen=True)
class LoopSignal:
    kind: str
    detail: str

    def as_dict(self) -> dict:
        return {"kind": self.kind, "detail": self.detail}


def _as_dict(message) -> dict:
    if isinstance(message, dict):
        return message
    model_dump = getattr(message, "model_dump", None)
    if callable(model_dump):
        try:
            return model_dump(mode="json")
        except TypeError:
            return model_dump()
    return {}


def _tool_calls(message) -> list[dict]:
    row = _as_dict(message)
    calls = row.get("tool_calls") or []
    result = []
    for call in calls:
        if isinstance(call, dict):
            result.append({
                "name": call.get("name", ""),
                "args": call.get("args", call.get("arguments", {})),
            })
        else:
            result.append({
                "name": getattr(call, "name", ""),
                "args": getattr(call, "args", {}),
            })
    return result


def _current_turn(messages) -> list:
    for index in range(len(messages) - 1, -1, -1):
        row = _as_dict(messages[index])
        if row.get("role") == "user":
            return list(messages[index:])
    return list(messages)


def _batch_fingerprint(calls: list[dict]) -> str:
    normalized = [
        (call["name"], json.dumps(call["args"], sort_keys=True, ensure_ascii=False, default=str))
        for call in calls
    ]
    return fingerprint(normalized)


def repeated_batch(messages, *, threshold: int = 2) -> LoopSignal | None:
    """Detect *consecutive* identical tool-call batches within one turn.

    Only adjacent repeats count: a legitimate retry after an intervening step
    (e.g. a failed command corrected and re-run) must not be mistaken for a loop.
    """
    streak: dict[str, int] = {}
    last_digest: str | None = None
    last_name = ""
    for message in _current_turn(messages):
        calls = _tool_calls(message)
        if not calls:
            continue
        digest = _batch_fingerprint(calls)
        if digest == last_digest:
            streak[digest] = streak.get(digest, 1) + 1
        else:
            streak[digest] = 1
        last_digest, last_name = digest, calls[0]["name"]
        if streak[digest] >= threshold:
            return LoopSignal("repeated_batch", f"Repeated tool batch: {last_name}")
    return None


def _list_paths(messages) -> list[str]:
    paths = []
    for message in _current_turn(messages):
        for call in _tool_calls(message):
            if call["name"] != "list_files":
                continue
            args = call["args"]
            if isinstance(args, dict):
                paths.append(str(args.get("path", ".")))
    return paths


def path_oscillation(messages, *, threshold: int = 3) -> LoopSignal | None:
    """Detect repeated listing of the same path (optionally with pattern churn)."""
    counts: dict[str, int] = {}
    for path in _list_paths(messages):
        counts[path] = counts.get(path, 0) + 1
        if counts[path] >= threshold:
            return LoopSignal("path_oscillation", f"Repeated list_files on {path}")
    return None


def repeated_read(messages, *, threshold: int = 5) -> LoopSignal | None:
    """Detect re-reading the same path many times within one turn.

    ``repeated_batch`` only matches identical argument batches and
    ``read_saturation`` only counts *distinct* paths, so neither sees the common
    analysis loop of paging through one large document with different ranges.
    Writes to the same path reset the streak: read/edit/read is normal coding.
    """
    streak_path: str | None = None
    streak = 0
    for message in _current_turn(messages):
        calls = _tool_calls(message)
        if not calls:
            continue
        names = {call["name"] for call in calls}
        reads = [call for call in calls if call["name"] in {"read", "read_files", "list_files"}]
        writes = names & {"write", "write_output", "edit", "apply_patch", "merge_delegations"}
        paths: set[str] = set()
        for call in reads:
            args = call["args"]
            if not isinstance(args, dict):
                continue
            if args.get("path"):
                paths.add(str(args["path"]))
            for item in args.get("files", []) or []:
                if isinstance(item, dict) and item.get("path"):
                    paths.add(str(item["path"]))
        sole = next(iter(paths)) if len(paths) == 1 else None
        if writes or sole is None or sole != streak_path:
            streak_path, streak = sole, 1 if sole and not writes else 0
            if not streak:
                continue
        else:
            streak += 1
        if streak >= threshold:
            return LoopSignal("repeated_read", f"Repeated read on {streak_path}")
    return None


def read_saturation(messages, *, threshold: int = 12) -> LoopSignal | None:
    """Detect reading many distinct files in one analysis turn without stopping.

    Coding turns legitimately read many files, so callers opt in by passing a
    lower threshold only for analysis sessions.
    """
    paths: set[str] = set()
    for message in _current_turn(messages):
        for call in _tool_calls(message):
            if call["name"] not in {"read", "read_files", "list_files"}:
                continue
            args = call["args"]
            if isinstance(args, dict) and args.get("path"):
                paths.add(str(args["path"]))
            for item in (args.get("files", []) if isinstance(args, dict) else []):
                if isinstance(item, dict) and item.get("path"):
                    paths.add(str(item["path"]))
    if len(paths) >= threshold:
        return LoopSignal("read_saturation", f"Read {len(paths)} distinct paths this turn")
    return None


def repeated_search(messages, *, threshold: int = 3) -> LoopSignal | None:
    """Detect the same search request repeated many times in one turn."""
    counts: dict[str, int] = {}
    last_query = ""
    for message in _current_turn(messages):
        for call in _tool_calls(message):
            if call["name"] not in {"search_files", "context_pack", "symbols"}:
                continue
            args = call["args"]
            if isinstance(args, dict):
                normalized = {
                    key: value
                    for key, value in args.items()
                    if key not in {"cursor", "max_results"}
                }
                last_query = str(args.get("query") or args.get("question") or "")
            else:
                normalized = {"args": args}
            digest = fingerprint({"name": call["name"], "args": normalized})
            counts[digest] = counts.get(digest, 0) + 1
            if counts[digest] >= threshold:
                return LoopSignal(
                    "repeated_search",
                    f"Repeated {call['name']} request: {last_query[:80]}",
                )
    return None


def no_new_info(messages, *, threshold: int = 2) -> LoopSignal | None:
    """Detect consecutive tool results returning identical content."""
    streak = 0
    last_digest: str | None = None
    for message in _current_turn(messages):
        row = _as_dict(message)
        if row.get("role") != "tool":
            continue
        content = row.get("content", "")
        digest = fingerprint(content if isinstance(content, str) else str(content))
        if digest == last_digest:
            streak += 1
        else:
            last_digest = digest
            streak = 1
        if streak >= threshold:
            return LoopSignal("no_new_info", "Tool results repeated without new information")
    return None


_PROGRESS_TOOLS = frozenset({
    "read",
    "read_files",
    "search_files",
    "context_pack",
    "symbols",
    "repo_map",
    "list_files",
    "code_navigation",
})


def read_without_progress(messages, *, threshold: int = 6) -> LoopSignal | None:
    """Detect many exploration calls without an edit or answer-producing step."""
    reads = 0
    for message in _current_turn(messages):
        row = _as_dict(message)
        if row.get("role") == "tool":
            continue
        calls = _tool_calls(message)
        if not calls:
            content = row.get("content")
            if row.get("role") == "assistant" and isinstance(content, str) and content.strip():
                reads = 0
            continue
        for call in calls:
            if call["name"] in _PROGRESS_TOOLS:
                reads += 1
            elif call["name"] in {
                "write", "write_output", "edit", "apply_patch", TERMINAL_TOOL,
                "merge_delegations",
            }:
                reads = 0
        if reads >= threshold:
            return LoopSignal(
                "read_without_progress",
                f"{reads} exploration calls without progress",
            )
    return None


def detect_loops(
    messages,
    *,
    repeated_threshold: int = 2,
    oscillation_threshold: int = 3,
    read_threshold: int | None = None,
    repeated_read_threshold: int | None = None,
    repeated_search_threshold: int | None = None,
    no_new_info_threshold: int | None = None,
    no_progress_threshold: int | None = None,
) -> LoopSignal | None:
    """Run all detectors, returning the first signal in priority order."""
    for signal in (
        repeated_batch(messages, threshold=repeated_threshold),
        path_oscillation(messages, threshold=oscillation_threshold),
        repeated_read(messages, threshold=repeated_read_threshold)
        if repeated_read_threshold else None,
        repeated_search(messages, threshold=repeated_search_threshold)
        if repeated_search_threshold else None,
        no_new_info(messages, threshold=no_new_info_threshold)
        if no_new_info_threshold else None,
        read_without_progress(messages, threshold=no_progress_threshold)
        if no_progress_threshold else None,
        read_saturation(messages, threshold=read_threshold) if read_threshold else None,
    ):
        if signal is not None:
            return signal
    return None
