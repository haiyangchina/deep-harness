"""Tests for generalized loop detection over dict and LangChain-shaped messages."""

from deep_harness.runtime.loops import (
    detect_loops,
    path_oscillation,
    read_saturation,
    repeated_batch,
    repeated_read,
)


def _call(name, args):
    return {"name": name, "args": args}


def test_repeated_batch_detects_same_listing():
    messages = [
        {"role": "user", "content": "list all files"},
        {"role": "assistant", "tool_calls": [_call("list_files", {"path": "."})]},
        {"role": "tool", "content": "..."},
        {"role": "assistant", "tool_calls": [_call("list_files", {"path": "."})]},
        {"role": "tool", "content": "..."},
        {"role": "assistant", "tool_calls": [_call("list_files", {"path": "."})]},
    ]
    signal = repeated_batch(messages, threshold=2)
    assert signal is not None
    assert signal.kind == "repeated_batch"


def test_repeated_batch_ignores_distinct_calls():
    messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "tool_calls": [_call("list_files", {"path": "."})]},
        {"role": "assistant", "tool_calls": [_call("search_files", {"query": "x"})]},
        {"role": "assistant", "tool_calls": [_call("read_files", {"files": []})]},
    ]
    assert repeated_batch(messages, threshold=2) is None


def test_path_oscillation_detects_same_path():
    repeated = {"role": "assistant", "tool_calls": [_call("list_files", {"path": "src/"})]}
    messages = [{"role": "user", "content": "q"}, *[repeated] * 3]
    signal = path_oscillation(messages, threshold=3)
    assert signal is not None and signal.kind == "path_oscillation"


def test_read_saturation_counts_distinct_paths():
    files = [{"path": f"src/f{i}.py"} for i in range(13)]
    messages = [
        {"role": "user", "content": "summarize"},
        {"role": "assistant", "tool_calls": [_call("read_files", {"files": files})]},
    ]
    signal = read_saturation(messages, threshold=12)
    assert signal is not None and signal.kind == "read_saturation"


def test_repeated_read_detects_same_path_with_different_ranges():
    messages = [
        {"role": "user", "content": "检查项目失败原因，给出修改方案"},
        *[
            {"role": "assistant", "tool_calls": [
                _call("read", {"path": "ARCHITECTURE.md", "offset": i * 100, "limit": 100})
            ]}
            for i in range(5)
        ],
    ]
    signal = repeated_read(messages, threshold=5)
    assert signal is not None and signal.kind == "repeated_read"
    assert repeated_read(messages, threshold=6) is None


def test_repeated_read_resets_on_write():
    messages = [
        {"role": "user", "content": "q"},
        *[
            item
            for i in range(4)
            for item in (
                {"role": "assistant", "tool_calls": [_call("read", {"path": "a.py"})]},
                {"role": "assistant", "tool_calls": [
                    _call("edit", {"path": "a.py", "old_text": "x", "new_text": "y"})
                ]},
            )
        ],
        *[
            {"role": "assistant", "tool_calls": [_call("read", {"path": "a.py"})]}
            for _ in range(4)
        ],
    ]
    assert repeated_read(messages, threshold=5) is None


def test_detect_loops_includes_repeated_read():
    messages = [
        {"role": "user", "content": "q"},
        *[
            {"role": "assistant", "tool_calls": [
                _call("read", {"path": "doc.md", "offset": i})
            ]}
            for i in range(5)
        ],
    ]
    signal = detect_loops(messages, repeated_read_threshold=5)
    assert signal is not None and signal.kind == "repeated_read"


def test_detect_loops_priority_order():
    repeated = {"role": "assistant", "tool_calls": [_call("list_files", {"path": "."})]}
    messages = [{"role": "user", "content": "q"}, *[repeated] * 3]
    signal = detect_loops(messages, repeated_threshold=2, oscillation_threshold=3)
    assert signal.kind == "repeated_batch"


def test_loop_detection_scoped_to_current_turn():
    old_turn = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "tool_calls": [_call("list_files", {"path": "."})]},
    ]
    new_turn = [
        {"role": "user", "content": "new"},
        {"role": "assistant", "tool_calls": [_call("read_files", {"files": []})]},
    ]
    assert repeated_batch(old_turn + new_turn, threshold=2) is None
