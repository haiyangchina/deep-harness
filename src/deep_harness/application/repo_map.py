"""Application service that builds, caches and refreshes the repository map."""

from __future__ import annotations

from pathlib import Path

from deep_harness.domain.identity import fingerprint
from deep_harness.domain.repo_map import FileSymbols, RepoMapResult, Symbol, build_result
from deep_harness.infrastructure.repo_map import build_file_symbols, collect_files
from deep_harness.server_config import number, setting


class RepoMapService:
    """Build a token-budgeted symbol map, preferring the workspace index.

    The service never mutates the workspace and never executes bundled content.
    With an available WorkspaceIndex, refresh reads symbols from the index
    instead of re-scanning the repository; otherwise it falls back to a bounded
    directory walk.
    """

    def __init__(
        self,
        workspace: Path,
        *,
        focus_paths: frozenset[str] = frozenset(),
        index=None,
        max_tokens: int | None = None,
    ):
        self.workspace = workspace
        self.focus_paths = focus_paths
        self.index = index
        self.max_tokens = max_tokens
        self._result: RepoMapResult | None = None
        self._signature = ""
        self._built = False

    def _files_from_index(self) -> tuple[list[FileSymbols], str]:
        rows = self.index.file_symbols()
        files = []
        for row in rows:
            symbols = tuple(
                Symbol(
                    name=item["name"],
                    kind=item["kind"],
                    line=int(item["line"]),
                    signature=item.get("signature") or item["name"],
                )
                for item in row.get("symbols", [])
            )
            files.append(
                FileSymbols(
                    path=row["path"],
                    symbols=symbols,
                    references=frozenset(row.get("references", [])),
                )
            )
        return files, self.index.manifest_digest()

    def _files_signature(self) -> str:
        if self.index is not None:
            state = self.index.status()
            if state.get("state") in {"fresh", "refreshing"}:
                return self.index.manifest_digest()
        rows = []
        for path in sorted(self.workspace.rglob("*")):
            if len(rows) >= number("repo_map.max_files"):
                break
            if not path.is_file() or path.is_symlink():
                continue
            if any(
                part in {".git", "node_modules", "__pycache__", ".venv", "dist", "build"}
                for part in path.parts
            ):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            rows.append(
                (path.relative_to(self.workspace).as_posix(), stat.st_size, stat.st_mtime_ns)
            )
        return fingerprint(rows)

    def refresh(self, *, force: bool = False) -> RepoMapResult:
        mode = str(setting("repo_map.refresh"))
        signature = self._files_signature()
        if not force and self._result is not None:
            if mode == "manual":
                return self._result
            if signature == self._signature:
                return self._result
        if not bool(setting("repo_map.enabled")):
            return RepoMapResult("", 0, 0, digest=signature)
        files: list[FileSymbols] = []
        used_index = False
        if self.index is not None:
            try:
                state = self.index.status()
                if state.get("state") in {"fresh", "refreshing"}:
                    files, signature = self._files_from_index()
                    used_index = True
            except Exception:
                files = []
        if not used_index:
            collected = collect_files(
                self.workspace,
                max_file_bytes=int(number("repo_map.max_file_bytes")),
                max_files=int(number("repo_map.max_files")),
            )
            files = build_file_symbols(collected)
        budget = (
            int(self.max_tokens)
            if self.max_tokens is not None
            else int(number("repo_map.token_budget"))
        )
        result = build_result(
            files,
            token_budget=budget,
            focus_paths=self.focus_paths,
            symbols_per_file=int(number("repo_map.symbols_per_file")),
            digest=signature,
        )
        scope = "focus" if self.focus_paths else "full"
        result = RepoMapResult(
            text=result.text,
            files_indexed=result.files_indexed,
            symbols_indexed=result.symbols_indexed,
            truncated=result.truncated,
            digest=result.digest,
            scope=scope,
        )
        self._result = result
        self._signature = signature
        self._built = True
        return result

    def get(self) -> RepoMapResult:
        return self.refresh()

    def render_prefix(self) -> str:
        """Render the stable static prefix injected into the system prompt."""
        if not bool(setting("repo_map.inject_prefix")):
            return ""
        result = self.get()
        if not result.text:
            return ""
        return "Repository symbol map (generated, read-only; signatures only):\n" + result.text
