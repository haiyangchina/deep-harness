"""Disposable per-workspace SQLite index: manifest, symbols, refs, imports, docs.

The index stores metadata only (paths, symbols, references, imports, document
headings) and never source text. It lives under ``<profile_home>/index`` and is
excluded from archives. Version mismatch or corruption rebuilds from scratch.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import subprocess
import threading
from pathlib import Path, PurePosixPath
from time import time

from deep_harness.application.config import WorkspaceIndexSettings, load_workspace_index_settings
from deep_harness.application.permissions import sensitive_path
from deep_harness.application.process_environment import command_environment
from deep_harness.domain.identity import fingerprint
from deep_harness.infrastructure.repo_map import DEFAULT_SOURCE_SUFFIXES, extract_symbols
from deep_harness.server_config import setting

WORKSPACE_INDEX_VERSION = 1
_INDEX_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_SKIP_DIRS = frozenset(setting("workspace.skip_directories")) | {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
}
_LANG_BY_SUFFIX = {
    ".py": "py",
    ".pyi": "py",
    ".ts": "ts",
    ".tsx": "tsx",
    ".js": "js",
    ".jsx": "jsx",
    ".mjs": "js",
    ".cjs": "js",
    ".java": "java",
    ".go": "go",
    ".rs": "rs",
    ".cs": "cs",
    ".md": "md",
    ".txt": "txt",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".sh": "sh",
    ".css": "css",
    ".html": "html",
    ".sql": "sql",
}
_IDENT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")
_KEYWORDS = frozenset(
    {
        "def",
        "class",
        "import",
        "from",
        "return",
        "async",
        "await",
        "function",
        "const",
        "let",
        "var",
        "export",
        "default",
        "interface",
        "type",
        "struct",
        "public",
        "private",
        "static",
        "void",
        "int",
        "string",
        "bool",
        "true",
        "false",
        "null",
        "None",
        "self",
        "this",
        "if",
        "else",
        "for",
        "while",
        "try",
        "catch",
        "with",
        "as",
        "in",
        "not",
        "and",
        "or",
        "new",
        "package",
        "func",
        "fn",
        "use",
        "mod",
        "pub",
        "impl",
        "match",
    }
)
_DOC_HEAD = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_PY_IMPORT = re.compile(r"^\s*(?:from\s+([.\w]+)\s+import\s+([^#]+)|import\s+([\w.,\s]+))")
_JS_IMPORT = re.compile(r"^\s*import\s+(?:.*?\s+from\s+)?['\"]([^'\"]+)['\"]")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
  path TEXT PRIMARY KEY,
  lang TEXT NOT NULL,
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  parse_ok INTEGER NOT NULL DEFAULT 1,
  is_test INTEGER NOT NULL DEFAULT 0,
  symbol_count INTEGER NOT NULL DEFAULT 0,
  line_count INTEGER NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS symbols (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT NOT NULL,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,
  signature TEXT NOT NULL DEFAULT '',
  line INTEGER NOT NULL,
  end_line INTEGER NOT NULL DEFAULT 0,
  container TEXT NOT NULL DEFAULT '',
  exported INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS ix_symbols_path_line ON symbols(path, line);
CREATE TABLE IF NOT EXISTS refs (
  path TEXT NOT NULL,
  line INTEGER NOT NULL,
  name TEXT NOT NULL,
  kind TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_refs_name ON refs(name);
CREATE INDEX IF NOT EXISTS ix_refs_path ON refs(path);
CREATE TABLE IF NOT EXISTS imports (
  src_path TEXT NOT NULL,
  target_path TEXT,
  module TEXT NOT NULL,
  names TEXT NOT NULL DEFAULT '[]',
  line INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_imports_src ON imports(src_path);
CREATE INDEX IF NOT EXISTS ix_imports_target ON imports(target_path);
CREATE TABLE IF NOT EXISTS doc_heads (
  path TEXT NOT NULL,
  line INTEGER NOT NULL,
  level INTEGER NOT NULL,
  text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_doc_heads_path ON doc_heads(path);
"""


def _lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve()) if path.exists() else str(path)
    with _LOCKS_GUARD:
        lock = _INDEX_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _INDEX_LOCKS[key] = lock
        return lock


def _index_path(base: Path, root: Path) -> Path:
    return base / f"{fingerprint(str(root.resolve()))[:16]}.sqlite3"


def _is_test_path(path: str) -> bool:
    lowered = path.lower()
    return (
        "/tests/" in f"/{lowered}"
        or "/test/" in f"/{lowered}"
        or lowered.startswith("tests/")
        or PurePosixPath(lowered).name.startswith("test_")
        or "_test." in lowered
        or ".test." in lowered
    )


def _symbol_end(lines: list[str], line: int) -> int:
    if line < 1 or line > len(lines):
        return line
    start = lines[line - 1]
    indent = len(start) - len(start.lstrip())
    end = line
    for index in range(line, len(lines)):
        row = lines[index]
        if not row.strip():
            continue
        current = len(row) - len(row.lstrip())
        if current <= indent and not row.lstrip().startswith((")", "}", "]")):
            break
        end = index + 1
        if end - line > 400:
            break
    return max(line, end)


def _parse_python_imports(text: str, path: str, known: set[str]):
    rows = []
    lines = text.splitlines()
    for number, line in enumerate(lines[:4000], 1):
        match = _PY_IMPORT.match(line)
        if not match:
            continue
        if match.group(1):
            module = match.group(1)
            names = [
                part.strip().split(" as ")[0] for part in match.group(2).split(",") if part.strip()
            ]
        else:
            modules = [
                part.strip().split(" as ")[0] for part in match.group(3).split(",") if part.strip()
            ]
            for module in modules:
                target = _resolve_module(module, path, known)
                rows.append((path, target, module, [], number))
            continue
        target = _resolve_module(module, path, known)
        rows.append((path, target, module, names, number))
    return rows[:80]


def _resolve_module(module: str, path: str, known: set[str]) -> str | None:
    if module.startswith("."):
        depth = len(module) - len(module.lstrip("."))
        base = PurePosixPath(path).parent
        for _ in range(depth - 1):
            base = base.parent
        module_path = module.lstrip(".")
        stem = (base / module_path.replace(".", "/")).as_posix() if module_path else base.as_posix()
    else:
        stem = module.replace(".", "/")
    candidates = [
        stem + ".py",
        stem + "/__init__.py",
        stem + ".ts",
        stem + ".tsx",
        stem + ".js",
        stem + ".jsx",
        stem + ".md",
        stem,
    ]
    for candidate in candidates:
        normalized = candidate.lstrip("./")
        if normalized in known:
            return normalized
    return None


def _parse_js_imports(text: str, path: str, known: set[str]):
    rows = []
    base = PurePosixPath(path).parent
    for number, line in enumerate(text.splitlines()[:4000], 1):
        match = _JS_IMPORT.match(line)
        if not match:
            continue
        spec = match.group(1)
        if spec.startswith("."):
            joined = (base / spec).as_posix()
            while "/../" in joined:
                joined = re.sub(r"[^/]+/\.\./", "", joined, count=1)
            stem = joined
        else:
            stem = spec
        target = None
        for suffix in ("", ".ts", ".tsx", ".js", ".jsx", ".md", "/index.ts", "/index.js"):
            candidate = (stem + suffix).lstrip("./")
            if candidate in known:
                target = candidate
                break
        rows.append((path, target, spec, [], number))
    return rows[:80]


class WorkspaceIndex:
    """Synchronous index handle; call from a worker thread."""

    def __init__(
        self,
        root: Path,
        base_dir: Path,
        *,
        settings: WorkspaceIndexSettings | None = None,
    ):
        self.root = Path(root).resolve()
        self.base_dir = Path(base_dir).resolve()
        self.settings = settings or load_workspace_index_settings()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.path = _index_path(self.base_dir, self.root)
        self._lock = _lock_for(self.path)

    # -- connection -----------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=5, check_same_thread=False)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA busy_timeout=5000")
        except sqlite3.DatabaseError:
            connection.close()
            raise
        return connection

    def _reset_files(self):
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            try:
                if candidate.exists():
                    candidate.unlink()
            except OSError:
                pass

    def _ensure_schema(self) -> sqlite3.Connection:
        connection = None
        try:
            connection = self._connect()
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version != WORKSPACE_INDEX_VERSION:
                connection.close()
                connection = None
                self._reset_files()
                connection = self._connect()
                connection.executescript(_SCHEMA)
                connection.execute(f"PRAGMA user_version={WORKSPACE_INDEX_VERSION}")
                connection.commit()
            else:
                exists = connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone()
                if not exists:
                    connection.executescript(_SCHEMA)
                    connection.commit()
            return connection
        except sqlite3.DatabaseError:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(self.path) + suffix)
                if not candidate.exists():
                    continue
                try:
                    candidate.replace(Path(str(self.path) + ".bad" + suffix))
                except OSError:
                    try:
                        candidate.unlink()
                    except OSError:
                        pass
            fresh = self._connect()
            fresh.executescript(_SCHEMA)
            fresh.execute(f"PRAGMA user_version={WORKSPACE_INDEX_VERSION}")
            fresh.commit()
            return fresh

    # -- meta -----------------------------------------------------------
    def _meta(self, connection) -> dict:
        try:
            rows = connection.execute("SELECT key, value FROM meta").fetchall()
        except sqlite3.DatabaseError:
            return {}
        return {row["key"]: row["value"] for row in rows}

    def status(self) -> dict:
        if not self.settings.enabled:
            return {
                "state": "unavailable",
                "partial": False,
                "partial_reason": "disabled",
                "indexed_at": None,
                "file_count": 0,
                "digest": "",
            }
        if not self.path.exists():
            return {
                "state": "unavailable",
                "partial": False,
                "partial_reason": "not_built",
                "indexed_at": None,
                "file_count": 0,
                "digest": "",
            }
        try:
            connection = self._ensure_schema()
        except sqlite3.DatabaseError:
            return {
                "state": "unavailable",
                "partial": False,
                "partial_reason": "corrupt",
                "indexed_at": None,
                "file_count": 0,
                "digest": "",
            }
        try:
            meta = self._meta(connection)
            count = connection.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        except sqlite3.DatabaseError:
            return {
                "state": "unavailable",
                "partial": False,
                "partial_reason": "corrupt",
                "indexed_at": None,
                "file_count": 0,
                "digest": "",
            }
        finally:
            connection.close()
        reason = meta.get("partial_reason") or None
        if reason == "refreshing":
            state = "refreshing"
        elif reason == "stale":
            state = "stale"
        elif meta.get("index_version"):
            state = "fresh"
        else:
            state = "unavailable"
        return {
            "state": state,
            "partial": bool(meta.get("partial") == "1"),
            "partial_reason": reason,
            "indexed_at": float(meta.get("indexed_at") or 0) or None,
            "file_count": count,
            "digest": meta.get("manifest_digest", ""),
            "git_head": meta.get("git_head", ""),
            "parser_version": meta.get("parser_version", ""),
            "root": str(self.root),
        }

    def manifest_digest(self) -> str:
        state = self.status()
        if state["state"] in {"fresh", "refreshing"}:
            return state["digest"]
        try:
            paths = self._collect_manifest()
        except OSError:
            return fingerprint([str(self.root)])
        return fingerprint(sorted((row[0], row[1]) for row in paths))

    # -- manifest collection -------------------------------------------
    def _collect_git(self):
        try:
            probe = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=str(self.root),
                capture_output=True,
                text=True,
                timeout=5,
                env=command_environment(),
            )
            if probe.returncode != 0 or probe.stdout.strip() != "true":
                return None, None
            listed = subprocess.run(
                ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                cwd=str(self.root),
                capture_output=True,
                timeout=10,
                env=command_environment(),
            )
            if listed.returncode != 0:
                return None, None
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(self.root),
                capture_output=True,
                text=True,
                timeout=5,
                env=command_environment(),
            )
            paths = [
                item.decode("utf-8", "replace") for item in listed.stdout.split(b"\x00") if item
            ]
            return paths, (head.stdout.strip() if head.returncode == 0 else "")
        except (OSError, subprocess.SubprocessError):
            return None, None

    def _collect_manifest(self):
        git_paths, _ = self._collect_git()
        collected: list[tuple[str, int, int]] = []
        total_bytes = 0
        partial_reason = None
        if git_paths is not None:
            for raw in sorted(set(git_paths)):
                normalized = raw.replace("\\", "/").lstrip("./")
                if not normalized or any(part in _SKIP_DIRS for part in normalized.split("/")):
                    continue
                target = (self.root / normalized).resolve()
                if not target.is_relative_to(self.root):
                    continue
                if sensitive_path(target) or target.is_symlink() or target.is_junction():
                    continue
                try:
                    if not target.is_file():
                        continue
                    stat = target.stat()
                except OSError:
                    continue
                if stat.st_size > self.settings.max_file_bytes:
                    continue
                if len(collected) >= self.settings.max_files:
                    partial_reason = "file_limit"
                    break
                if total_bytes + stat.st_size > self.settings.max_total_bytes:
                    partial_reason = "byte_limit"
                    break
                total_bytes += stat.st_size
                collected.append((normalized, stat.st_size, stat.st_mtime_ns))
            return collected, partial_reason

        def walk(directory: Path):
            nonlocal total_bytes, partial_reason
            try:
                entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
            except OSError:
                return
            for entry in entries:
                if len(collected) >= self.settings.max_files:
                    partial_reason = "file_limit"
                    return
                path = Path(entry.path)
                if entry.is_symlink() or path.is_junction():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in _SKIP_DIRS:
                        continue
                    walk(path)
                    if partial_reason:
                        return
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                if sensitive_path(path):
                    continue
                try:
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.st_size > self.settings.max_file_bytes:
                    continue
                if total_bytes + stat.st_size > self.settings.max_total_bytes:
                    partial_reason = "byte_limit"
                    return
                total_bytes += stat.st_size
                collected.append(
                    (path.relative_to(self.root).as_posix(), stat.st_size, stat.st_mtime_ns)
                )

        walk(self.root)
        return collected, partial_reason

    # -- parsing --------------------------------------------------------
    def _parse_file(self, path: str, data: bytes, text: str):
        suffix = Path(path).suffix.lower()
        lang = _LANG_BY_SUFFIX.get(suffix, suffix.lstrip(".") or "text")
        lines = text.splitlines()
        symbols = []
        if suffix in DEFAULT_SOURCE_SUFFIXES:
            for symbol in extract_symbols(text, suffix):
                symbols.append(
                    {
                        "path": path,
                        "name": symbol.name,
                        "kind": symbol.kind,
                        "signature": symbol.signature,
                        "line": symbol.line,
                        "end_line": _symbol_end(lines, symbol.line),
                        "container": "",
                        "exported": 1
                        if "export " in lines[symbol.line - 1]
                        or not lines[symbol.line - 1].startswith((" ", "\t"))
                        else 0,
                    }
                )
        refs = []
        seen_refs = set()
        for number, line in enumerate(lines, 1):
            if len(refs) >= self.settings.max_refs_per_file:
                break
            for match in _IDENT.finditer(line):
                name = match.group(0)
                if name in _KEYWORDS or name in seen_refs:
                    continue
                seen_refs.add(name)
                kind = "call" if line[match.end() : match.end() + 1] == "(" else "reference"
                refs.append((path, number, name, kind))
                if len(refs) >= self.settings.max_refs_per_file:
                    break
        known = self._known_files_cache if hasattr(self, "_known_files_cache") else set()
        if suffix in {".py", ".pyi"}:
            imports = _parse_python_imports(text, path, known)
        elif suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}:
            imports = _parse_js_imports(text, path, known)
        else:
            imports = []
        docs = []
        if suffix in {".md", ".markdown", ".rst"} or lang == "md":
            for number, line in enumerate(lines[:2000], 1):
                match = _DOC_HEAD.match(line)
                if match:
                    docs.append((path, number, len(match.group(1)), match.group(2)[:200]))
        return {
            "lang": lang,
            "sha256": hashlib.sha256(data).hexdigest(),
            "line_count": len(lines),
            "is_test": 1 if _is_test_path(path) else 0,
            "symbols": symbols,
            "refs": refs,
            "imports": imports,
            "docs": docs,
        }

    # -- refresh --------------------------------------------------------
    def refresh(self, *, force: bool = False) -> dict:
        if not self.settings.enabled:
            return self.status()
        with self._lock:
            connection = self._ensure_schema()
            try:
                meta = self._meta(connection)
                now = time()
                if (
                    not force
                    and meta.get("index_version") == str(WORKSPACE_INDEX_VERSION)
                    and meta.get("partial_reason") != "refreshing"
                    and float(meta.get("indexed_at") or 0) + self.settings.manifest_ttl_seconds
                    > now
                ):
                    return self.status()
                manifest, partial_reason = self._collect_manifest()
                self._known_files_cache = {row[0] for row in manifest}
                manifest_map = {path: (size, mtime) for path, size, mtime in manifest}
                existing = {
                    row["path"]: (row["size"], row["mtime_ns"])
                    for row in connection.execute("SELECT path, size, mtime_ns FROM files")
                }
                deleted = sorted(set(existing) - set(manifest_map))
                changed = sorted(
                    path
                    for path, stat in manifest_map.items()
                    if path not in existing or existing[path] != stat or force
                )
                batch = changed[: self.settings.batch_files]
                still_pending = len(changed) > len(batch)
                connection.execute("BEGIN")
                for path in deleted:
                    connection.execute("DELETE FROM symbols WHERE path=?", (path,))
                    connection.execute("DELETE FROM refs WHERE path=?", (path,))
                    connection.execute("DELETE FROM imports WHERE src_path=?", (path,))
                    connection.execute("DELETE FROM doc_heads WHERE path=?", (path,))
                    connection.execute("DELETE FROM files WHERE path=?", (path,))
                for path in batch:
                    target = self.root / path
                    try:
                        data = target.read_bytes()
                        if len(data) > self.settings.max_file_bytes or b"\x00" in data:
                            raise UnicodeError("binary")
                        text = data.decode("utf-8")
                    except (OSError, UnicodeError):
                        connection.execute(
                            "INSERT OR REPLACE INTO files(path, lang, size, mtime_ns, sha256,"
                            " parse_ok, is_test, symbol_count, line_count, updated_at)"
                            " VALUES(?,?,?,?,?,0,0,0,0,?)",
                            (
                                path,
                                Path(path).suffix.lstrip(".") or "text",
                                manifest_map[path][0],
                                manifest_map[path][1],
                                "",
                                now,
                            ),
                        )
                        continue
                    parsed = self._parse_file(path, data, text)
                    connection.execute("DELETE FROM symbols WHERE path=?", (path,))
                    connection.execute("DELETE FROM refs WHERE path=?", (path,))
                    connection.execute("DELETE FROM imports WHERE src_path=?", (path,))
                    connection.execute("DELETE FROM doc_heads WHERE path=?", (path,))
                    connection.execute(
                        "INSERT OR REPLACE INTO files(path, lang, size, mtime_ns, sha256,"
                        " parse_ok, is_test, symbol_count, line_count, updated_at)"
                        " VALUES(?,?,?,?,?,1,?,?,?,?)",
                        (
                            path,
                            parsed["lang"],
                            manifest_map[path][0],
                            manifest_map[path][1],
                            parsed["sha256"],
                            parsed["is_test"],
                            len(parsed["symbols"]),
                            parsed["line_count"],
                            now,
                        ),
                    )
                    for symbol in parsed["symbols"]:
                        connection.execute(
                            "INSERT INTO symbols(path, name, kind, signature, line, end_line,"
                            " container, exported) VALUES(?,?,?,?,?,?,?,?)",
                            (
                                symbol["path"],
                                symbol["name"],
                                symbol["kind"],
                                symbol["signature"],
                                symbol["line"],
                                symbol["end_line"],
                                symbol["container"],
                                symbol["exported"],
                            ),
                        )
                    connection.executemany(
                        "INSERT INTO refs(path, line, name, kind) VALUES(?,?,?,?)",
                        parsed["refs"],
                    )
                    import json as _json

                    connection.executemany(
                        "INSERT INTO imports(src_path, target_path, module, names, line)"
                        " VALUES(?,?,?,?,?)",
                        [
                            (row[0], row[1], row[2], _json.dumps(row[3]), row[4])
                            for row in parsed["imports"]
                        ],
                    )
                    connection.executemany(
                        "INSERT INTO doc_heads(path, line, level, text) VALUES(?,?,?,?)",
                        parsed["docs"],
                    )
                current_state = self.status()
                if current_state["state"] == "refreshing" and not changed:
                    partial_reason = None
                digest = fingerprint(sorted((path, size, mtime) for path, size, mtime in manifest))
                updating = still_pending or bool(partial_reason)
                reason_value = "refreshing" if still_pending else (partial_reason or "")
                meta_rows = {
                    "index_version": str(WORKSPACE_INDEX_VERSION),
                    "workspace_root": str(self.root),
                    "parser_version": "v1",
                    "manifest_digest": digest,
                    "indexed_at": str(now),
                    "partial": "1" if updating else "0",
                    "partial_reason": reason_value,
                }
                git_head = ""
                _, git_head = self._collect_git()
                if git_head:
                    meta_rows["git_head"] = git_head
                for key, value in meta_rows.items():
                    connection.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value)
                    )
                connection.commit()
                return self.status()
            except Exception:
                try:
                    connection.rollback()
                except sqlite3.DatabaseError:
                    pass
                try:
                    connection.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES('partial_reason','stale')"
                    )
                    connection.commit()
                except sqlite3.DatabaseError:
                    pass
                raise
            finally:
                connection.close()

    # -- queries --------------------------------------------------------
    def _query(self, function):
        if not self.settings.enabled or not self.path.exists():
            return None
        try:
            connection = self._ensure_schema()
        except sqlite3.DatabaseError:
            return None
        try:
            return function(connection)
        except sqlite3.DatabaseError:
            return None
        finally:
            connection.close()

    def lookup_symbols(self, terms, *, limit: int = 60) -> list[dict]:
        cleaned = [str(term).lower() for term in terms if str(term).strip()]
        if not cleaned:
            return []

        def run(connection):
            clauses = []
            params: list = []
            for term in cleaned[:12]:
                clauses.append("lower(s.name) = ?")
                params.append(term)
                clauses.append("lower(s.name) LIKE ?")
                params.append(term + "%")
                clauses.append("s.signature LIKE ?")
                params.append("%" + term + "%")
            rows = connection.execute(
                "SELECT s.path, s.name, s.kind, s.signature, s.line, s.end_line,"
                " f.is_test FROM symbols s JOIN files f ON f.path = s.path"
                f" WHERE {' OR '.join(clauses)}"
                " ORDER BY f.is_test ASC, length(s.name) ASC, s.path ASC, s.line ASC LIMIT ?",
                (*params, max(1, min(limit, 500))),
            ).fetchall()
            return [dict(row) for row in rows]

        return self._query(run) or []

    def lookup_docs(self, terms, *, limit: int = 20) -> list[dict]:
        cleaned = [str(term).lower() for term in terms if str(term).strip()][:12]
        if not cleaned:
            return []

        def run(connection):
            params: list = []
            clauses = []
            for term in cleaned:
                clauses.append("lower(text) LIKE ?")
                params.append("%" + term + "%")
            rows = connection.execute(
                f"SELECT path, line, level, text FROM doc_heads WHERE {' OR '.join(clauses)}"
                " ORDER BY path ASC, line ASC LIMIT ?",
                (*params, max(1, min(limit, 100))),
            ).fetchall()
            return [dict(row) for row in rows]

        return self._query(run) or []

    def neighbors(self, paths: list[str]) -> list[str]:
        if not paths:
            return []

        def run(connection):
            placeholders = ",".join("?" for _ in paths)
            rows = connection.execute(
                f"SELECT DISTINCT target_path AS path FROM imports"
                f" WHERE src_path IN ({placeholders}) AND target_path IS NOT NULL"
                f" UNION SELECT DISTINCT src_path AS path FROM imports"
                f" WHERE target_path IN ({placeholders})",
                (*paths, *paths),
            ).fetchall()
            return [row["path"] for row in rows if row["path"] not in paths]

        return self._query(run) or []

    def lookup_refs(self, name: str, *, limit: int = 60) -> list[dict]:
        def run(connection):
            rows = connection.execute(
                "SELECT r.path, r.line, r.name, r.kind, f.is_test FROM refs r"
                " JOIN files f ON f.path = r.path WHERE lower(r.name)=lower(?)"
                " ORDER BY f.is_test ASC, r.path ASC, r.line ASC LIMIT ?",
                (name, max(1, min(limit, 500))),
            ).fetchall()
            return [dict(row) for row in rows]

        return self._query(run) or []

    def search_symbols_page(
        self,
        query: str,
        *,
        path_glob: str = "*",
        limit: int = 40,
        offset: int = 0,
        include_refs: bool = True,
    ) -> tuple[list[dict], bool]:
        lowered = (query or "").lower()

        def run(connection):
            rows = []
            if include_refs:
                rows = connection.execute(
                    "SELECT r.path, r.line, r.name, r.kind, f.is_test FROM refs r"
                    " JOIN files f ON f.path = r.path WHERE lower(r.name) = ?"
                    " OR lower(r.name) LIKE ? ORDER BY r.path, r.line",
                    (lowered, lowered + "%"),
                ).fetchall()
            symbol_rows = connection.execute(
                "SELECT s.path, s.line, s.name, s.kind, s.end_line, s.signature, f.is_test"
                " FROM symbols s JOIN files f ON f.path = s.path"
                " WHERE lower(s.name) = ? OR lower(s.name) LIKE ?"
                " ORDER BY f.is_test ASC, s.path ASC, s.line ASC",
                (lowered, lowered + "%"),
            ).fetchall()
            merged = []
            seen = set()
            for row in symbol_rows:
                key = (row["path"], row["line"], row["name"], "definition")
                if key not in seen:
                    seen.add(key)
                    merged.append(
                        {
                            "path": row["path"],
                            "line": row["line"],
                            "name": row["name"],
                            "kind": "definition",
                            "symbol_kind": row["kind"],
                            "end_line": row["end_line"],
                            "signature": row["signature"],
                            "is_test": row["is_test"],
                        }
                    )
            for row in rows:
                kind = row["kind"]
                if kind == "call":
                    kind = "call"
                elif kind != "import":
                    kind = "reference"
                key = (row["path"], row["line"], row["name"], kind)
                if key in seen:
                    continue
                seen.add(key)
                merged.append(
                    {
                        "path": row["path"],
                        "line": row["line"],
                        "name": row["name"],
                        "kind": kind,
                        "symbol_kind": row["kind"],
                        "is_test": row["is_test"],
                    }
                )
            import fnmatch as _fnmatch

            filtered = [row for row in merged if _fnmatch.fnmatch(row["path"], path_glob or "*")]
            filtered.sort(key=lambda row: (row["is_test"], row["path"], row["line"]))
            page = filtered[offset : offset + limit]
            return [dict(row) for row in page], len(filtered) > offset + limit

        result = self._query(run)
        if result is None:
            return [], False
        return result

    def doc_heads(self, path: str) -> list[dict]:
        def run(connection):
            rows = connection.execute(
                "SELECT line, level, text FROM doc_heads WHERE path=? ORDER BY line", (path,)
            ).fetchall()
            return [dict(row) for row in rows]

        return self._query(run) or []

    def file_symbols(self) -> list[dict]:
        def run(connection):
            symbol_rows = connection.execute(
                "SELECT path, name, kind, line, end_line, signature FROM symbols"
                " ORDER BY path, line, name"
            ).fetchall()
            ref_rows = connection.execute(
                "SELECT DISTINCT path, name FROM refs ORDER BY path, name"
            ).fetchall()
            files: dict[str, dict] = {}
            for row in symbol_rows:
                entry = files.setdefault(
                    row["path"], {"path": row["path"], "symbols": [], "references": []}
                )
                entry["symbols"].append(
                    {
                        "name": row["name"],
                        "kind": row["kind"],
                        "line": row["line"],
                        "end_line": row["end_line"],
                        "signature": row["signature"] or row["name"],
                    }
                )
            for row in ref_rows:
                entry = files.setdefault(
                    row["path"], {"path": row["path"], "symbols": [], "references": []}
                )
                entry["references"].append(row["name"])
            return [files[path] for path in sorted(files)]

        return self._query(run) or []

    def file_sha(self, path: str) -> str | None:
        def run(connection):
            row = connection.execute("SELECT sha256 FROM files WHERE path=?", (path,)).fetchone()
            return row["sha256"] if row else None

        return self._query(run)


def open_index(scope, *, settings: WorkspaceIndexSettings | None = None) -> WorkspaceIndex:
    """Open the index for a ProfileScope using its state directory."""
    base = Path(scope.state_root) / "index"
    return WorkspaceIndex(Path(scope.workspace), base, settings=settings)


_INDEX_REGISTRY: dict[str, WorkspaceIndex] = {}
_REGISTRY_GUARD = threading.Lock()


def shared_index(scope, *, settings: WorkspaceIndexSettings | None = None) -> WorkspaceIndex:
    root = Path(scope.workspace).resolve()
    base = Path(scope.state_root) / "index"
    key = str(base / f"{fingerprint(str(root))[:16]}.sqlite3")
    with _REGISTRY_GUARD:
        existing = _INDEX_REGISTRY.get(key)
        if existing is not None and (settings is None or existing.settings == settings):
            return existing
        index = WorkspaceIndex(root, base, settings=settings)
        _INDEX_REGISTRY[key] = index
        return index
