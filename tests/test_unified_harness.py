"""Unified kernel: one engine contract, full tool grant, no tiers."""

from test_atomic_tools import ScriptModel

from deep_harness.application.capabilities import ALL_BUILTIN_TOOLS, derive_grants
from deep_harness.bootstrap import ProjectHost
from deep_harness.runtime.models import LangChainModel


def test_all_builtin_tools_granted_without_selection():
    assert set(derive_grants()) == ALL_BUILTIN_TOOLS
    assert set(derive_grants(mcp_tools=("mcp__server__tool",))) == (
        ALL_BUILTIN_TOOLS | {"mcp__server__tool"}
    )


async def test_deep_session_gets_full_tool_set(tmp_path):
    host = ProjectHost(
        tmp_path / "state", tmp_path, lambda scope: LangChainModel(ScriptModel(calls=[]))
    )
    try:
        app = await host.application("one")
        session = await app.create_session("create", "task", engine="deep")
        assert set(session.tools) == ALL_BUILTIN_TOOLS
        assert session.engine == "deep"
        assert not hasattr(session, "harness")
    finally:
        await host.close()


async def test_standard_session_excludes_delegation_tools(tmp_path):
    host = ProjectHost(
        tmp_path / "state", tmp_path, lambda scope: LangChainModel(ScriptModel(calls=[]))
    )
    try:
        app = await host.application("one")
        session = await app.create_session("create", "task", engine="standard")
        assert session.engine == "standard"
        assert not set(session.tools) & {"delegate_task", "check_delegation", "merge_delegations"}
    finally:
        await host.close()
