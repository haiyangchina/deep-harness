"""Regression tests for focused coding turns and interrupted-result evidence."""

import json
from types import SimpleNamespace

from langchain_core.messages import HumanMessage

from deep_harness.runtime.deep import HarnessRuntime
from deep_harness.runtime.guard import FOCUSED_READS, focused_coding_turn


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


def test_focused_reads_keep_granted_web_tools_but_not_writes():
    expected = {"read", "search_files", "web_search", "web_fetch", "web_extract", "web_research"}
    assert expected <= FOCUSED_READS
    assert not FOCUSED_READS & {"bash", "write", "edit", "apply_patch", "delegate_task"}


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
