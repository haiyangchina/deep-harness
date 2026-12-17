"""Repository-map domain types and ranking, independent of any framework.

A repo map is a deterministic, token-budgeted outline of the symbols that
matter most in a codebase. It is not RAG and holds no vector index: symbols are
extracted from source, ranked on a cross-file reference graph with a
personalized PageRank, and rendered as signatures. The same inputs always
produce the same map, so it is auditable and safe to cache by content digest.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePath


@dataclass(frozen=True)
class Symbol:
    name: str
    kind: str  # class | function | method
    line: int
    signature: str = ""


@dataclass
class FileSymbols:
    path: str
    symbols: tuple[Symbol, ...] = ()
    references: frozenset[str] = frozenset()

    @property
    def names(self) -> frozenset[str]:
        return frozenset(symbol.name for symbol in self.symbols)


@dataclass(frozen=True)
class RankedSymbol:
    path: str
    symbol: Symbol
    score: float


def _is_significant(name: str) -> bool:
    """Aider-style naming heuristic: long snake/camel/kebab names matter more."""
    if len(name) < 8:
        return False
    return "_" in name or "-" in name or any(char.isupper() for char in name[1:])


def _weight(name: str, focus_names: frozenset[str]) -> float:
    if name in focus_names:
        return 50.0
    if _is_significant(name):
        return 10.0
    if name.startswith("_"):
        return 0.1
    return 1.0


def personalized_pagerank(
    files: list[FileSymbols],
    *,
    focus_paths: frozenset[str] = frozenset(),
    damping: float = 0.85,
    iterations: int = 24,
) -> dict[str, float]:
    """Rank files by personalized PageRank over the reference graph.

    An edge runs from a file that references a symbol to the file that defines
    it. Edge weight follows the naming/focus heuristics. The restart
    distribution concentrates on focus files, so editing a file surfaces the
    symbols it depends on. Implementation is self-contained (no networkx) to
    keep the domain layer framework-free and the dependency optional.
    """
    if not files:
        return {}
    paths = [item.path for item in files]
    index = {path: i for i, path in enumerate(paths)}
    n = len(paths)
    focus_names = frozenset(
        name
        for item in files
        if item.path in focus_paths
        for name in item.names
    )

    out_weight: list[dict[int, float]] = [{} for _ in range(n)]
    definition_count: dict[str, int] = {}
    for item in files:
        for name in item.names:
            definition_count[name] = definition_count.get(name, 0) + 1

    for source in files:
        si = index[source.path]
        for name in source.references:
            if name not in definition_count or definition_count[name] > 5:
                continue
            for target in files:
                if target.path == source.path or name not in target.names:
                    continue
                weight = _weight(name, focus_names)
                if source.path in focus_paths:
                    weight *= 50.0
                out_weight[si][index[target.path]] = (
                    out_weight[si].get(index[target.path], 0.0) + weight
                )

    if focus_paths:
        restart = [1.0 / len(focus_paths) if path in focus_paths else 0.0 for path in paths]
    else:
        restart = [1.0 / n] * n

    rank = [1.0 / n] * n
    for _ in range(iterations):
        nxt = [(1 - damping) * restart[i] for i in range(n)]
        dangling = 0.0
        for i in range(n):
            total = sum(out_weight[i].values())
            if not total:
                dangling += rank[i]
                continue
            for target, weight in out_weight[i].items():
                nxt[target] += damping * rank[i] * weight / total
        for i in range(n):
            nxt[i] += damping * dangling * restart[i]
        rank = nxt
    return {paths[i]: rank[i] for i in range(n)}


def rank_symbols(
    files: list[FileSymbols],
    *,
    focus_paths: frozenset[str] = frozenset(),
    damping: float = 0.85,
) -> list[RankedSymbol]:
    """Flatten ranked files into a stable, score-ordered symbol list."""
    scores = personalized_pagerank(files, focus_paths=focus_paths, damping=damping)
    ranked: list[RankedSymbol] = []
    for item in sorted(files, key=lambda f: (-scores.get(f.path, 0.0), f.path)):
        base = scores.get(item.path, 0.0)
        for symbol in sorted(item.symbols, key=lambda s: (s.line, s.name)):
            ranked.append(RankedSymbol(item.path, symbol, base))
    return ranked


def render_map(
    ranked: list[RankedSymbol],
    *,
    token_budget: int,
    chars_per_token: float = 4.0,
    symbols_per_file: int = 12,
) -> str:
    """Fit the highest-ranked symbol signatures into a token budget.

    Uses a greedy prefix selection with the standard 4-chars/token heuristic;
    the budget is a hard ceiling. Files are emitted once with their leading
    signatures so the map reads like a directory of what exists.
    """
    if token_budget <= 0:
        return ""
    ceiling = int(token_budget * chars_per_token)
    lines: list[str] = []
    used = 0
    emitted: dict[str, int] = {}
    for row in ranked:
        count = emitted.get(row.path, 0)
        if count >= symbols_per_file:
            continue
        label = PurePath(row.path).as_posix()
        signature = row.symbol.signature or f"{row.symbol.kind} {row.symbol.name}"
        line = f"{label}: {signature}"
        if used + len(line) + 1 > ceiling:
            continue
        lines.append(line)
        used += len(line) + 1
        emitted[row.path] = count + 1
    return "\n".join(lines)


@dataclass
class RepoMapResult:
    text: str
    files_indexed: int
    symbols_indexed: int
    truncated: bool = False
    digest: str = ""
    scope: str = "full"


def build_result(
    files: list[FileSymbols],
    *,
    token_budget: int,
    focus_paths: frozenset[str] = frozenset(),
    symbols_per_file: int = 12,
    digest: str = "",
) -> RepoMapResult:
    ranked = rank_symbols(files, focus_paths=focus_paths)
    text = render_map(ranked, token_budget=token_budget, symbols_per_file=symbols_per_file)
    return RepoMapResult(
        text=text,
        files_indexed=len(files),
        symbols_indexed=sum(len(item.symbols) for item in files),
        truncated=bool(ranked) and not text,
        digest=digest,
    )
