"""Deterministic multi-file evidence packer (the ``context_pack`` tool)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from deep_harness.application.workspace import SearchFilesArgs, search_files
from deep_harness.domain.context_policy import extract_terms
from deep_harness.domain.models import DomainError
from deep_harness.infrastructure.tokenizer import count_tokens
from deep_harness.server_config import number


class ContextPackArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str | None = Field(default=None, max_length=2000)
    terms: list[str] = Field(default_factory=list, max_length=12)
    focus_paths: list[str] = Field(default_factory=list, max_length=8)
    max_tokens: int = Field(
        default=number("workspace_index.context_pack_default_tokens"),
        ge=300,
        le=8000,
    )
    include_tests: bool = True
    max_sections: int = Field(default=12, ge=1, le=24)

    @field_validator("terms")
    @classmethod
    def validate_terms(cls, values):
        clean = []
        for value in values:
            if not isinstance(value, str) or not 1 <= len(value.strip()) <= 64:
                raise ValueError("Each search term must be 1-64 characters")
            clean.append(value.strip())
        return clean


class IndexProtocol(Protocol):
    def status(self) -> dict: ...

    def lookup_symbols(self, terms, *, limit=60) -> list[dict]: ...

    def lookup_docs(self, terms, *, limit=20) -> list[dict]: ...


def _segment(lines: list[str], start: int, end: int, context_lines: int, max_snippet_lines: int):
    start = max(1, start - context_lines)
    end = min(len(lines), end + context_lines)
    if end - start + 1 > max_snippet_lines:
        end = start + max_snippet_lines - 1
    return start, end


def _symbol_span(lines, symbol):
    start = int(symbol.get("line") or 1)
    end = int(symbol.get("end_line") or 0)
    if end <= start:
        end = start
        for offset in range(1, min(8, len(lines) - start + 1)):
            row = lines[start - 1 + offset]
            if row and not row.startswith((" ", "\t")) and not row.startswith((")", "}", "]")):
                break
            end = start + offset
    return start, end


def context_pack(
    arguments: ContextPackArgs,
    workspace_path,
    candidate_path,
    *,
    index=None,
) -> dict:
    terms = extract_terms(arguments.question, arguments.terms)
    if not terms and not arguments.focus_paths:
        raise DomainError("invalid_query", "context_pack requires question/terms or focus_paths")
    workspace = workspace_path(".").resolve()
    context_lines = int(number("workspace_index.context_pack_context_lines"))
    max_snippet_lines = int(number("context.max_snippet_lines"))
    max_file_bytes = int(number("workspace_index.max_file_bytes"))
    include_tests = arguments.include_tests

    scores: dict[str, dict] = {}
    symbols_by_path: dict[str, list[dict]] = {}
    literal_lines: dict[str, list[int]] = {}
    index_state = "unavailable"
    backend = "rg"

    def add(path: str, score: float, reason: str):
        if (
            not isinstance(path, str)
            or not path
            or path.startswith("/")
            or ".." in Path(path).parts
        ):
            return
        try:
            target = candidate_path(path)
        except DomainError:
            return
        if not target.is_file():
            return
        if not include_tests and (
            re.search(r"(^|/)(tests?|__tests__)/", path)
            or re.search(r"(^|/)test[_-]", Path(path).name)
        ):
            score *= 0.3
        entry = scores.setdefault(path, {"path": path, "score": 0.0, "reasons": []})
        entry["score"] += score
        if reason not in entry["reasons"]:
            entry["reasons"].append(reason)

    # 1) index-based symbol/doc candidates when available
    if index is not None and hasattr(index, "lookup_symbols"):
        try:
            status = index.status() if hasattr(index, "status") else {}
            index_state = status.get("state", "fresh")
            found = index.lookup_symbols(terms, limit=80)
            if found:
                backend = "index+rg"
            for row in found:
                name = row.get("name", "")
                boost = 3.0 + (2.0 if name in terms else 0.0)
                add(row["path"], boost, "symbol")
                symbols_by_path.setdefault(row["path"], []).append(row)
            if hasattr(index, "lookup_docs"):
                for row in index.lookup_docs(terms, limit=20):
                    add(row["path"], 1.0, "doc")
        except Exception:
            index_state = "unavailable"

    # 2) focus paths and live literal hits
    for raw in arguments.focus_paths:
        focus = raw.strip().lstrip("./")
        if not focus:
            continue
        try:
            target = candidate_path(focus)
        except DomainError:
            continue
        if target.is_dir():
            try:
                for child in sorted(target.iterdir())[:40]:
                    if child.is_file():
                        add(child.relative_to(workspace).as_posix(), 2.0, "focus")
            except OSError:
                continue
        elif target.is_file():
            add(focus, 2.0, "focus")

    for term in terms[:8]:
        try:
            result = search_files(
                SearchFilesArgs(
                    path=".",
                    query=term,
                    max_results=min(40, int(number("workspace.max_results"))),
                    context_lines=0,
                ),
                workspace_path,
                candidate_path,
            )
        except (DomainError, OSError, UnicodeError):
            continue
        seen_counts: dict[str, int] = {}
        for match in result.get("matches", []):
            path = match["path"]
            seen_counts[path] = seen_counts.get(path, 0) + 1
            literal_lines.setdefault(path, []).append(int(match["line"]))
        for path, hits in seen_counts.items():
            add(path, 0.5 + min(1.0, hits / 8.0), "literal")
        if result.get("backend"):
            backend = result["backend"] if backend == "rg" else backend

    if not scores:
        return {
            "sections": [],
            "symbols": [],
            "unread_candidates": [],
            "estimated_tokens": 0,
            "estimated": True,
            "truncated": False,
            "index_state": index_state,
            "backend": backend,
            "guidance": (
                "No files matched. Try narrower terms, search_files, "
                "or list_files(recursive=false)."
            ),
            "next_actions": ["search_files", "list_files"],
        }

    # 3) import-neighbor boost is provided by the index when available.
    if index is not None and hasattr(index, "neighbors"):
        try:
            top_paths = [
                row["path"]
                for row in sorted(scores.values(), key=lambda r: (-r["score"], r["path"]))[:4]
            ]
            for neighbor in index.neighbors(top_paths):
                if neighbor not in scores:
                    add(neighbor, 0.4, "import_neighbor")
        except Exception:
            pass

    ordered = sorted(scores.values(), key=lambda row: (-row["score"], row["path"]))

    # 4) select bounded snippets, re-reading from disk and verifying hashes
    sections = []
    symbols_out = []
    used_tokens = 0
    reserve = 220
    budget = (
        max(300, min(arguments.max_tokens, int(number("workspace_index.context_pack_max_tokens"))))
        - reserve
    )
    truncated = False
    for entry in ordered:
        if len(sections) >= arguments.max_sections:
            truncated = True
            break
        path = entry["path"]
        try:
            target = candidate_path(path)
            data = target.read_bytes()
        except (DomainError, OSError):
            continue
        if len(data) > max_file_bytes or b"\x00" in data:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        sha = hashlib.sha256(data).hexdigest()
        lines = text.splitlines() or [""]
        spans: list[tuple[int, int, str]] = []
        for symbol in symbols_by_path.get(path, [])[:4]:
            start, end = _symbol_span(lines, symbol)
            spans.append((start, end, "symbol"))
            symbols_out.append(
                {
                    "path": path,
                    "name": symbol.get("name"),
                    "kind": symbol.get("kind", "definition"),
                    "line": symbol.get("line"),
                    "signature": symbol.get("signature", ""),
                    "reason": "symbol",
                }
            )
        for line in sorted(set(literal_lines.get(path, [])))[:4]:
            if 1 <= line <= len(lines):
                spans.append((line, line, "literal"))
        if not spans:
            spans.append(
                (1, min(len(lines), 40), entry["reasons"][0] if entry["reasons"] else "focus")
            )
        # merge/limit spans per file
        merged: list[tuple[int, int, str]] = []
        for start, end, why in spans:
            start, end = _segment(lines, start, end, context_lines, max_snippet_lines)
            if merged and start <= merged[-1][1] + 2:
                prev_start, prev_end, prev_why = merged[-1]
                merged[-1] = (prev_start, max(prev_end, end), prev_why)
            else:
                merged.append((start, end, why))
        for start, end, why in merged[:2]:
            body = "\n".join(lines[start - 1 : end])
            tokens = count_tokens(body)["tokens"] + 20
            if used_tokens + tokens > budget:
                # try a clipped window
                available = budget - used_tokens
                if available < 60:
                    truncated = True
                    break
                keep_lines = max(1, int((end - start + 1) * available / max(1, tokens)))
                end = min(end, start + keep_lines - 1)
                body = "\n".join(lines[start - 1 : end])
                tokens = count_tokens(body)["tokens"] + 20
                truncated = True
            if used_tokens + tokens > budget:
                break
            used_tokens += tokens
            sections.append(
                {
                    "path": path,
                    "start_line": start,
                    "end_line": end,
                    "sha256": sha,
                    "reason": why,
                    "text": body,
                }
            )
            if len(sections) >= arguments.max_sections:
                truncated = True
                break
    unread = [
        {"path": row["path"], "score": round(row["score"], 2), "reason": ",".join(row["reasons"])}
        for row in ordered
        if row["path"] not in {section["path"] for section in sections}
    ][:10]
    return {
        "sections": sections,
        "symbols": symbols_out[:40],
        "unread_candidates": unread,
        "estimated_tokens": used_tokens + reserve,
        "estimated": True,
        "truncated": truncated,
        "index_state": index_state,
        "backend": backend,
        "guidance": (
            "Read specific files/ranges with read_files; re-run context_pack with focus_paths "
            "or narrower terms if more evidence is needed."
            if sections
            else "No section fit the token budget; reduce max_tokens scope or read files directly."
        ),
        "next_actions": ["read_files", "search_files"],
    }
