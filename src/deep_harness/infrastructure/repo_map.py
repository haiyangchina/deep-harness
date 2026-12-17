"""tree-sitter symbol extraction for the repository map.

Parsing degrades gracefully: tree-sitter plus a grammar is used when present,
otherwise a conservative line-based extractor keeps the map functional. Parsed
results are pure data (domain ``FileSymbols``) so ranking stays framework free.
Generated, vendored and oversized files are skipped to avoid context bloat.
"""

from __future__ import annotations

import re
from pathlib import Path

from deep_harness.domain.repo_map import FileSymbols, Symbol

DEFAULT_SOURCE_SUFFIXES = frozenset(
    {".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".java", ".go", ".rs", ".cs"}
)
_DEFAULT_QUERY = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:def|class|function)\s+([A-Za-z_]\w*)"
    r"\s*(?:\(([^)]*)\))?\s*(?:->\s*([^:\{]+))?\s*:?"
)
_SKIP_PARTS = frozenset(
    {".git", ".state", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
)


def _signature(kind: str, name: str, args: str, ret: str) -> str:
    args = " ".join(args.split())
    ret = " ".join(ret.split()).rstrip(":")
    if kind == "class":
        return f"class {name}"
    tail = f" -> {ret}" if ret else ""
    return f"{kind} {name}({args}){tail}"


def _extract_treesitter(text: str, suffix: str) -> tuple[Symbol, ...]:
    """Extract top-level symbols via tree-sitter when a grammar is available."""
    try:

        parser_map = None
        try:
            from tree_sitter_language_pack import get_parser  # type: ignore

            parser_map = get_parser
        except ImportError:
            pass
        language = {
            ".py": "python", ".pyi": "python", ".ts": "typescript",
            ".tsx": "tsx", ".js": "javascript", ".jsx": "javascript",
            ".java": "java", ".go": "go", ".rs": "rust", ".cs": "c_sharp",
        }.get(suffix)
        if parser_map is None or language is None:
            return ()
        parser = parser_map(language)
        tree = parser.parse(text.encode("utf-8"))
        node_types = {
            "function_definition": "function", "class_definition": "class",
            "function_declaration": "function", "class_declaration": "class",
            "method_definition": "method", "method_declaration": "method",
        }
        found: list[Symbol] = []
        stack = [tree.root_node]
        while stack:
            node = stack.pop()
            kind = node_types.get(node.type)
            if kind:
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    name = name_node.text.decode("utf-8", "replace")
                    first = text.splitlines()[node.start_point[0]].strip()
                    match = _DEFAULT_QUERY.match(first)
                    signature = _signature(
                        kind, name, match.group(2) or "" if match else "",
                        match.group(3) or "" if match else "",
                    )
                    found.append(Symbol(name, kind, node.start_point[0] + 1, signature))
                continue
            stack.extend(reversed(node.children))
        return tuple(found)
    except Exception:
        return ()


def _extract_regex(text: str) -> tuple[Symbol, ...]:
    found: list[Symbol] = []
    for number, line in enumerate(text.splitlines(), 1):
        match = _DEFAULT_QUERY.match(line)
        if not match:
            continue
        name = match.group(1)
        raw = line.strip().lstrip("export ").lstrip()
        kind = "class" if raw.startswith("class ") else "function"
        signature = _signature(kind, name, match.group(2) or "", match.group(3) or "")
        found.append(Symbol(name, kind, number, signature))
    return tuple(found)


def extract_symbols(text: str, suffix: str) -> tuple[Symbol, ...]:
    """Return symbols with line numbers and compact signatures."""
    symbols = _extract_treesitter(text, suffix)
    return symbols if symbols else _extract_regex(text)


def _references(text: str, definitions: frozenset[str]) -> frozenset[str]:
    if not definitions:
        return frozenset()
    words = re.findall(r"\b[A-Za-z_]\w*\b", text)
    return frozenset(word for word in words if word in definitions)


def collect_files(
    root: Path,
    *,
    suffixes: frozenset[str] = DEFAULT_SOURCE_SUFFIXES,
    max_file_bytes: int = 200_000,
    max_files: int = 2000,
) -> list[tuple[str, str, str]]:
    """Walk ``root`` and return ``(relative_path, suffix, text)`` triples."""
    collected: list[tuple[str, str, str]] = []
    for path in sorted(root.rglob("*")):
        if len(collected) >= max_files:
            break
        if not path.is_file() or path.is_symlink():
            continue
        if any(part in _SKIP_PARTS for part in path.parts):
            continue
        suffix = path.suffix.lower()
        if suffix not in suffixes:
            continue
        try:
            if path.stat().st_size > max_file_bytes:
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        collected.append((path.relative_to(root).as_posix(), suffix, text))
    return collected


def build_file_symbols(collected: list[tuple[str, str, str]]) -> list[FileSymbols]:
    """Build ``FileSymbols`` including the cross-file reference sets."""
    raw = [(path, extract_symbols(text, suffix), text) for path, suffix, text in collected]
    all_names = frozenset(symbol.name for _, symbols, _ in raw for symbol in symbols)
    return [
        FileSymbols(path, symbols, _references(text, all_names))
        for path, symbols, text in raw
    ]
