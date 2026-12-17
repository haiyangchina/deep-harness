"""Measure offline coding-workspace primitives against a repeatable generated repository."""

import argparse
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from deep_harness.application.symbols import SymbolArgs, python_symbols, symbols
from deep_harness.domain.models import ProfileScope
from deep_harness.infrastructure.coding_workspace import capture, changes_between


def measure(action, runs):
    timings = []
    for _ in range(runs):
        started = perf_counter()
        action()
        timings.append((perf_counter() - started) * 1000)
    return round(median(timings), 1)


def locate(project, query, *, cold=False):
    if cold:
        python_symbols.cache_clear()

    def resolve(value):
        return project / value

    request = SymbolArgs(query=query)
    pages = 0
    while True:
        page = symbols(request, resolve, resolve)
        pages += 1
        if page["matches"]:
            return pages, page["matches"][0]
        if not page["next_cursor"]:
            raise ValueError(f"No Python definition or syntactic reference for {query!r}")
        request = request.model_copy(update={"cursor": page["next_cursor"]})


def benchmark(count, runs):
    with TemporaryDirectory(prefix="deep-harness-benchmark-") as directory:
        temporary = Path(directory)
        project = temporary / "project"
        project.mkdir()
        for index in range(count):
            path = project / f"module_{index:05}.py"
            path.write_text(f"def symbol_{index}():\n    return {index}\n", encoding="utf-8")
        name = f"module_{count - 1:05}.py"
        target = project / name
        state = temporary / "state"
        scope = ProfileScope("benchmark", state, project, state)

        query = f"symbol_{count - 1}"
        pages, match = locate(project, query)
        if match["path"] != name:
            raise RuntimeError("Fixture target was not located")
        cold_ms = measure(lambda: locate(project, query, cold=True), runs)
        warm_ms = measure(lambda: locate(project, query), runs)
        original = capture(scope, include_text=True)
        if not original["complete"]:
            raise RuntimeError("Fixture exceeds workspace observation limits")
        target.write_text("def replaced():\n    return 1\n", encoding="utf-8")

        def observe():
            change = changes_between(original, capture(scope, include_text=True))
            if len(change["files"]) != 1 or change["files"][0]["path"] != name:
                raise RuntimeError("Expected fixture change is missing")

        return {
            "files": count, "runs": runs, "symbol_pages": pages,
            "cold_symbols_ms_median": cold_ms, "warm_symbols_ms_median": warm_ms,
            "workspace_diff_ms_median": measure(observe, runs),
        }


def benchmark_workspace(project, query, runs):
    with TemporaryDirectory(prefix="deep-harness-benchmark-") as directory:
        state = Path(directory)
        scope = ProfileScope("benchmark", state, project, state)
        pages, match = locate(project, query)
        original = capture(scope, include_text=True)
        return {
            "workspace": str(project),
            "files_observed": len(original["files"]),
            "complete_observation": original["complete"],
            "runs": runs,
            "symbol_pages": pages,
            "first_symbol_match": match,
            "cold_symbols_ms_median": measure(
                lambda: locate(project, query, cold=True), runs,
            ),
            "warm_symbols_ms_median": measure(lambda: locate(project, query), runs),
            "workspace_rescan_ms_median": measure(
                lambda: changes_between(original, capture(scope, include_text=True)), runs,
            ),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=1500)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--workspace", type=Path, help="Observe an existing repository read-only")
    parser.add_argument("--query", help="Exact Python symbol to find in an existing repository")
    options = parser.parse_args()
    if not 1 <= options.files <= 10000 or not 1 <= options.runs <= 20:
        parser.error("Use 1–10000 files and 1–20 repetitions")
    if bool(options.workspace) != bool(options.query):
        parser.error("--workspace and --query must be supplied together")
    if options.workspace and not options.workspace.is_dir():
        parser.error("--workspace must be a directory")
    try:
        result = (
            benchmark_workspace(options.workspace.resolve(), options.query, options.runs)
            if options.workspace else benchmark(options.files, options.runs)
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
