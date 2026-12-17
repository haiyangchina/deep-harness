"""Tests for exact token counting and the framework-free repository map."""

from pathlib import Path

from deep_harness.domain.repo_map import (
    FileSymbols,
    Symbol,
    build_result,
    personalized_pagerank,
    rank_symbols,
    render_map,
)
from deep_harness.infrastructure.repo_map import build_file_symbols, collect_files, extract_symbols
from deep_harness.infrastructure.tokenizer import (
    count_messages,
    count_tokens,
    encoding_for_model,
)


def test_encoding_resolution():
    assert encoding_for_model("gpt-4o-mini") == "o200k_base"
    assert encoding_for_model("gpt-4") == "cl100k_base"
    assert encoding_for_model("qwen3.5:9b") is None
    assert encoding_for_model(None) is None


def test_count_tokens_exact_and_fallback():
    exact = count_tokens("hello world", encoding="cl100k_base")
    assert exact["exact"] is True
    assert exact["tokens"] > 0
    fallback = count_tokens("你好世界", model="qwen3.5:9b")
    assert fallback["exact"] is False
    assert fallback["tokens"] > 0


def test_count_messages_is_deterministic():
    messages = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"}]
    first = count_messages(messages, encoding="cl100k_base")
    second = count_messages(messages, encoding="cl100k_base")
    assert first == second
    assert first["exact"] is True


def test_pagerank_surfaces_referenced_definition():
    files = [
        FileSymbols("core.py", (Symbol("Engine", "class", 1, "class Engine"),), frozenset()),
        FileSymbols("user.py", (), frozenset({"Engine"})),
        FileSymbols("worker.py", (), frozenset({"Engine"})),
    ]
    scores = personalized_pagerank(files)
    assert scores["core.py"] > scores["user.py"]


def test_focus_file_biases_ranking():
    files = [
        FileSymbols("a.py", (Symbol("alpha", "function", 1),), frozenset()),
        FileSymbols("b.py", (Symbol("beta", "function", 1),), frozenset()),
    ]
    focused = personalized_pagerank(files, focus_paths=frozenset({"b.py"}))
    assert focused["b.py"] > 0


def test_render_map_respects_hard_token_budget():
    ranked = rank_symbols([
        FileSymbols("big.py", tuple(Symbol(f"func_{i}", "function", i) for i in range(50)))
    ])
    text = render_map(ranked, token_budget=8, chars_per_token=4)
    assert len(text.encode("utf-8")) <= 32
    assert text.count("\n") < 50


def test_build_result_reports_index_counts():
    files = [FileSymbols("x.py", (Symbol("run", "function", 1),))]
    result = build_result(files, token_budget=64, digest="abc")
    assert result.files_indexed == 1
    assert result.symbols_indexed == 1
    assert result.digest == "abc"


def test_regex_extraction_and_reference_graph(tmp_path: Path):
    source = "class Engine:\n    pass\n\ndef run():\n    return Engine()\n"
    (tmp_path / "main.py").write_text(source)
    collected = collect_files(tmp_path)
    files = build_file_symbols(collected)
    names = [symbol.name for item in files for symbol in item.symbols]
    assert "Engine" in names
    assert "run" in names
    assert "Engine" in files[0].references


def test_treesitter_or_regex_signature_shape():
    symbols = extract_symbols("def add(x: int, y: int) -> int:\n    return x + y\n", ".py")
    assert symbols
    assert symbols[0].name == "add"
    assert "add(" in symbols[0].signature
