"""Regression tests for focused coding turns and interrupted-result evidence."""

import json
from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from deep_harness.runtime.deep import HarnessRuntime
from deep_harness.runtime.guard import (
    FOCUSED_READS,
    deliverable_turn,
    deliverable_written,
    exploration_batches,
    finalization_instruction,
    focused_coding_turn,
)


def _session(*tools):
    return SimpleNamespace(tools=set(tools))


def test_explicit_internet_request_is_not_local_only_focus():
    session = _session("read_files", "search_files", "web_search")
    assert focused_coding_turn(
        [HumanMessage(content="它是一个开源的项目，联网搜索")], session
    ) is False
    assert focused_coding_turn(
        [HumanMessage(content="Search the web for its online documentation")], session
    ) is False


def test_local_analysis_still_uses_focused_reads():
    session = _session("read_files", "search_files", "web_search")
    assert focused_coding_turn([HumanMessage(content="分析项目代码结构")], session) is True
    assert focused_coding_turn([HumanMessage(content="修改项目代码")], session) is False
    assert focused_coding_turn(
        [HumanMessage(content="分析项目代码")], session, coding=False
    ) is False
    assert focused_coding_turn(
        [HumanMessage(content="分析项目代码")], _session("web_search")
    ) is False


def test_deliverable_analysis_requests_keep_write_available():
    """Architecture and document requests must not lose the write tool to read-only focus."""
    session = _session("read_files", "write", "search_files")
    for prompt in (
        "详细分析项目，给出项目的整体架构",
        "画出项目架构图",
        "把分析结果输出到 Markdown 文件",
        "Save an architecture diagram as markdown",
    ):
        assert focused_coding_turn([HumanMessage(content=prompt)], session) is False
    assert focused_coding_turn([HumanMessage(content="分析项目代码结构")], session) is True


def test_deliverable_helpers_track_batches_and_written_paths():
    def batch(call_id, name, args):
        return (
            AIMessage(
                content="",
                tool_calls=[{"id": call_id, "name": name, "args": args, "type": "tool_call"}],
            ),
            ToolMessage(content="{}", tool_call_id=call_id, name=name),
        )

    messages = [HumanMessage(content="详细分析项目，给出项目的整体架构")]
    assert deliverable_turn(messages) is True
    messages.extend(batch("c1", "list_files", {"path": "."}))
    messages.extend(batch("c2", "read_files", {"files": [{"path": "README.md"}]}))
    assert exploration_batches(messages) == 2
    assert deliverable_written(messages) is False

    messages.append(AIMessage(content="", tool_calls=[{
        "id": "c3", "name": "write",
        "args": {"path": "notes.py", "content": "print(1)"}, "type": "tool_call",
    }]))
    messages.append(ToolMessage(
        content=json.dumps({"path": "notes.py", "sha256": "x"}),
        tool_call_id="c3", name="write",
    ))
    assert deliverable_written(messages) is False

    document = "# A\n```mermaid\nflowchart TB\nA-->B\n```"
    messages.append(AIMessage(content="", tool_calls=[{
        "id": "c4", "name": "write",
        "args": {"path": "project-architecture.md", "content": document},
        "type": "tool_call",
    }]))
    messages.append(ToolMessage(
        content=json.dumps({"path": "project-architecture.md", "sha256": "y"}),
        tool_call_id="c4", name="write",
    ))
    assert deliverable_written(messages) is True


def test_exploration_batches_ignore_the_in_flight_message():
    messages = [
        HumanMessage(content="详细分析项目，给出项目的整体架构"),
        AIMessage(
            content="",
            tool_calls=[{
                "id": "c1", "name": "list_files", "args": {"path": "."}, "type": "tool_call",
            }],
        ),
        ToolMessage(content="{}", tool_call_id="c1", name="list_files"),
        # The model just issued this call; its tool message does not exist yet.
        AIMessage(
            content="",
            tool_calls=[{
                "id": "c2", "name": "read_files",
                "args": {"files": [{"path": "README.md"}]}, "type": "tool_call",
            }],
        ),
    ]
    assert exploration_batches(messages) == 1


def test_finalization_asks_for_mermaid_when_diagram_requested():
    message = finalization_instruction(
        [HumanMessage(content="详细分析项目，给出项目的整体架构")], "admission-1"
    )
    assert "mermaid" in message.content.lower()
    assert "Markdown" in message.content
    assert "JSON" in message.content  # tells the model not to use a JSON envelope
    plain = finalization_instruction(
        [HumanMessage(content="检查项目代码结构并给出说明")], "admission-1"
    )
    assert "mermaid" not in plain.content.lower()


def test_focused_reads_keep_granted_web_tools_but_not_writes():
    expected = {"read", "search_files", "web_search", "web_fetch", "web_extract", "web_research"}
    assert expected <= FOCUSED_READS
    assert not FOCUSED_READS & {"terminal", "write", "edit", "apply_patch", "delegate_task"}


async def test_partial_result_keeps_attempted_empty_search_as_evidence():
    messages = [
        {
            "id": "a1",
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "name": "search_files", "args": {"query": "pi agent"}}
            ],
        },
        {
            "id": "t1",
            "role": "tool",
            "tool_call_id": "c1",
            "content": json.dumps({"context": [], "files_scanned": 200}),
        },
    ]

    class Receipts:
        async def has_dispatched_effects(self, claim):
            return False

    class Store:
        async def history(self, session_id, admission_id=None):
            return messages

    runtime = SimpleNamespace(
        receipts=Receipts(),
        claim=SimpleNamespace(admission=SimpleNamespace(id="a1")),
        session=SimpleNamespace(id="s1"),
        store=Store(),
    )
    result = await HarnessRuntime.partial_coding_result(
        runtime, "coding_read_tool_denied"
    )
    assert result["status"] == "interrupted"
    assert "已尝试 search_files（无可用回执）" in result["result"]
    assert "No confirmed coding evidence collected" not in result["result"]


async def test_partial_result_still_reports_no_evidence_without_any_reads():
    class Receipts:
        async def has_dispatched_effects(self, claim):
            return False

    class Store:
        async def history(self, session_id, admission_id=None):
            return []

    runtime = SimpleNamespace(
        receipts=Receipts(),
        claim=SimpleNamespace(admission=SimpleNamespace(id="a1")),
        session=SimpleNamespace(id="s1"),
        store=Store(),
    )
    result = await HarnessRuntime.partial_coding_result(runtime, "budget_exhausted")
    assert "No confirmed coding evidence collected" in result["result"]
