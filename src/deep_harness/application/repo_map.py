"""Application service that builds, caches and refreshes the repository map."""

from __future__ import annotations

from pathlib import Path

from deep_harness.domain.identity import fingerprint
from deep_harness.domain.repo_map import RepoMapResult
from deep_harness.infrastructure.repo_map import build_file_symbols, collect_files
from deep_harness.server_config import number, setting


class RepoMapService:
    """Build a token-budgeted symbol map with a content-addressed memory cache.

    Refresh modes mirror aider: ``always`` rebuilds every call, ``manual``
    reuses the cached map until explicitly invalidated, ``files`` rebuilds only
    when the set of (path, size, mtime) changes, and ``auto`` rebuilds unless a
    recent build was fast enough to be cheap. The service never mutates the
    workspace and never executes bundled content.
    """

    def __init__(self, workspace: Path, *, focus_paths: frozenset[str] = frozenset()):
        self.workspace = workspace
        self.focus_paths = focus_paths
        self._result: RepoMapResult | None = None
        self._signature = ""
        self._built = False

    def _files_signature(self) -> str:
        rows = []
        for path in sorted(self.workspace.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            rows.append((
                path.relative_to(self.workspace).as_posix(), stat.st_size, stat.st_mtime_ns,
            ))
        return fingerprint(rows)

    def refresh(self, *, force: bool = False) -> RepoMapResult:
        mode = str(setting("repo_map.refresh"))
        signature = self._files_signature()
        if not force and self._result is not None:
            if mode == "manual":
                return self._result
            if mode == "files" and signature == self._signature:
                return self._result
            if mode == "auto" and signature == self._signature:
                return self._result
        if not bool(setting("repo_map.enabled")):
            return RepoMapResult("", 0, 0, digest=signature)
        collected = collect_files(
            self.workspace,
            max_file_bytes=int(number("repo_map.max_file_bytes")),
            max_files=int(number("repo_map.max_files")),
        )
        files = build_file_symbols(collected)
        from deep_harness.domain.repo_map import build_result

        self._result = build_result(
            files,
            token_budget=int(number("repo_map.token_budget")),
            focus_paths=self.focus_paths,
            symbols_per_file=int(number("repo_map.symbols_per_file")),
            digest=signature,
        )
        self._signature = signature
        self._built = True
        return self._result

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
