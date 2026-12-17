"""Bounded, content-versioned symbol lookup backed by the workspace index."""

import ast
import base64
import binascii
import fnmatch
import json
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from deep_harness.application.workspace import SearchFilesArgs, git_visibility, search_entries
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError


class SymbolArgs(SearchFilesArgs):
    pattern: str = "*.py"
    max_results: int = Field(default=40, ge=1, le=100)


class NavigationArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=4096)
    operation: Literal["definition", "references", "symbols", "diagnostics"]
    line: int = Field(default=1, ge=1)
    character: int = Field(default=0, ge=0)
    query: str = Field(default="", max_length=512)


@lru_cache(maxsize=256)
def python_symbols(source):
    try:
        tree = ast.parse(source)
    except (SyntaxError, UnicodeError, ValueError, RecursionError):
        return ()
    result = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            result.append((node.name, node.lineno, "definition"))
        elif isinstance(node, ast.Name):
            result.append((node.id, node.lineno, "reference"))
        elif isinstance(node, ast.Attribute):
            result.append((node.attr, node.lineno, "reference"))
    return tuple(result)


def _decode_cursor(token, identity):
    try:
        if len(token) > 32768:
            raise ValueError
        data = json.loads(base64.urlsafe_b64decode(token))
        if (
            not isinstance(data, dict)
            or data.get("v") != 2
            or data.get("identity") != identity
            or data.get("backend") not in {"index", "python"}
            or type(data.get("offset")) is not int
            or data["offset"] < 0
            or not isinstance(data.get("after", {}), dict)
        ):
            raise ValueError
        return data
    except (ValueError, TypeError, binascii.Error, json.JSONDecodeError) as exc:
        raise DomainError(
            "search_cursor_invalid", "Cursor does not match this symbol lookup"
        ) from exc


def _encode_cursor(identity, backend, offset, after=None):
    payload = {"v": 2, "identity": identity, "backend": backend, "offset": offset}
    if after is not None:
        payload["after"] = after
    return base64.urlsafe_b64encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    ).decode()


def symbols(arguments, workspace_path, candidate_path, index=None):
    root = workspace_path(arguments.path)
    workspace = workspace_path(".")
    if not root.is_dir():
        raise DomainError("not_directory", "Choose a workspace directory")
    identity = fingerprint(
        {
            "kind": "symbols",
            "root": str(root),
            "pattern": arguments.pattern,
            "query": arguments.query,
            "max_results": arguments.max_results,
        }
    )
    cursor = None
    if arguments.cursor:
        cursor = _decode_cursor(arguments.cursor, identity)
    offset = int(cursor["offset"]) if cursor else 0
    index_state = "unavailable"
    if index is not None and hasattr(index, "status"):
        try:
            index_state = index.status().get("state", "unavailable")
        except Exception:
            index_state = "unavailable"
    use_index = index is not None and (
        (index_state in {"fresh", "refreshing"} and cursor is None)
        or (cursor is not None and cursor.get("backend") == "index")
    )
    if use_index:
        page, more = index.search_symbols_page(
            arguments.query,
            path_glob=arguments.pattern,
            limit=arguments.max_results,
            offset=offset,
            include_refs=True,
        )
        matches = [
            {
                "path": row["path"],
                "line": row["line"],
                "kind": row["kind"],
                **({"symbol_kind": row["symbol_kind"]} if row.get("symbol_kind") else {}),
            }
            for row in page
        ]
        next_cursor = (
            _encode_cursor(identity, "index", offset + len(matches)) if more and matches else None
        )
        return {
            "matches": matches,
            "truncated": next_cursor is not None,
            "next_cursor": next_cursor,
            "backend": "index",
            "index_state": index_state,
        }

    position = ()
    file_offset = 0
    if cursor is not None and cursor.get("backend") == "python":
        position = tuple((cursor.get("after") or {}).get("position") or ())
        file_offset = int(cursor["offset"])
    matches = []

    def result(next_cursor):
        return {
            "matches": matches,
            "truncated": next_cursor is not None,
            "next_cursor": next_cursor,
            "backend": "python",
            "index_state": index_state,
        }

    scanned = visited = 0
    entries = search_entries(
        root, (), position, candidate_path, workspace, git_visibility(root, workspace)
    )
    for current, name, is_directory in entries:
        if position and current < position:
            continue
        if visited >= 2000:
            cursor = _encode_cursor(
                identity, "python", 0, {"position": list(current)}
            )
            return result(cursor)
        visited += 1
        if is_directory or not fnmatch.fnmatch("/".join(current), arguments.pattern):
            continue
        if scanned >= 200:
            cursor = _encode_cursor(
                identity, "python", 0, {"position": list(current)}
            )
            return result(cursor)
        scanned += 1
        try:
            with candidate_path(name).open("rb") as stream:
                data = stream.read(65537)
        except (OSError, DomainError):
            continue
        if len(data) > 65536 or b"\0" in data:
            continue
        first = file_offset if current == position else 0
        for index, (symbol, line, kind) in enumerate(python_symbols(data)[first:], first):
            if arguments.query != symbol:
                continue
            if len(matches) == arguments.max_results:
                cursor = _encode_cursor(
                    identity, "python", index, {"position": list(current)}
                )
                return result(cursor)
            matches.append({"path": name, "line": line, "kind": kind})
    return result(None)
