"""Capability manifest is the single source of truth for session grants."""

import pytest

from deep_harness.application.capabilities import (
    ALL_BUILTIN_TOOLS,
    CAPABILITY_VERSION,
    CORE_TOOLS,
    EXTENSION_TOOLS,
    READ_ONLY_CORE,
    WEB_TOOLS,
    derive_grants,
    manifest,
)
from deep_harness.application.tools import TOOL_ARGUMENTS
from deep_harness.application.workspace import CODING_TOOLS, MUTATING_TOOLS, READ_TOOLS
from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError
from deep_harness.runtime.models import DiagnosticModel
from deep_harness.transports.api import CreateSession, create_api


def test_manifest_describes_four_core_capabilities():
    data = manifest()
    assert data["capability_version"] == CAPABILITY_VERSION
    assert [cap["key"] for cap in data["capabilities"]] == [
        "file_read",
        "file_write",
        "task_control",
        "command_exec",
        "web_access",
    ]
    assert all("sub_capabilities" not in cap for cap in data["capabilities"])
    assert data["core_tools"] == list(CORE_TOOLS)
    assert len(CORE_TOOLS) == 15 and "local_time" not in CORE_TOOLS
    assert {"repo_map", "context_pack", "load_skill", "task_plan"} <= set(CORE_TOOLS)
    assert set(WEB_TOOLS) <= set(CORE_TOOLS)
    assert set(WEB_TOOLS) <= set(READ_ONLY_CORE)
    assert set(data["extensions"]) == set(EXTENSION_TOOLS)
    assert set(data["all_builtin_tools"]) == ALL_BUILTIN_TOOLS
    assert [scope["key"] for scope in data["access_scopes"]] == [
        "file_operations",
        "terminal_commands",
        "internet_access",
    ]
    policy = data["permission_policy"]
    assert set(policy["matrix"]) == {"ask", "auto", "full"}
    assert policy["matrix"]["ask"]["file_write:workspace"] == "per_call"
    assert policy["matrix"]["auto"]["file_write:workspace"] == "per_round"
    assert policy["matrix"]["auto"]["terminal:workspace"] == "per_call"
    assert policy["matrix"]["auto"]["internet:external"] == "per_call"
    assert policy["matrix"]["full"]["file_write:workspace"] == "exempt"
    assert policy["matrix"]["full"]["file_read:workspace"] == "exempt"
    assert policy["requires_acknowledgement"] == ["full"]
    assert data["hard_boundaries"]


def test_full_tool_set_matches_registered_tool_arguments():
    assert ALL_BUILTIN_TOOLS == set(TOOL_ARGUMENTS)
    assert len(ALL_BUILTIN_TOOLS) == 23


def test_api_contract_has_no_harness_field():
    body = CreateSession(request_id="x", prompt="p")
    assert not hasattr(body, "harness")


def test_workspace_constants_are_derived():
    assert set(READ_ONLY_CORE) == {
        "read", "list_files", "search_files", "repo_map", "context_pack", "load_skill",
        "task_plan", *WEB_TOOLS,
    }
    assert not set(WEB_TOOLS) & MUTATING_TOOLS
    assert set(READ_TOOLS) == set(READ_ONLY_CORE)
    assert {"write", "write_output", "edit", "terminal", "apply_patch"} <= MUTATING_TOOLS
    assert set(CORE_TOOLS) | {
        "apply_patch", "symbols", "code_navigation", "read_files",
    } == set(CODING_TOOLS)
    assert set(CODING_TOOLS) <= ALL_BUILTIN_TOOLS
    assert set(MUTATING_TOOLS) <= ALL_BUILTIN_TOOLS


def test_derive_grants_gives_full_set():
    assert derive_grants() == tuple(sorted(ALL_BUILTIN_TOOLS))
    assert set(derive_grants()) & MUTATING_TOOLS


def test_extensions_are_ignored_and_mcp_is_explicit():
    # Legacy extension flags are wire-compatible no-ops: everything is granted.
    assert derive_grants(("delegate_task",)) == tuple(sorted(ALL_BUILTIN_TOOLS))
    assert derive_grants(("save_memory",)) == tuple(sorted(ALL_BUILTIN_TOOLS))
    assert "mcp__srv__tool" in derive_grants(mcp_tools=("mcp__srv__tool",))
    with pytest.raises(DomainError, match="mcp__server__tool"):
        derive_grants(mcp_tools=("mcp__broken",))


def test_api_exposes_capabilities_route(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path)
    app = create_api(host, "local-operator-token-" + "x" * 32)
    paths = {getattr(route, "path", None) for route in app.routes}
    assert "/profiles/{profile_id}/capabilities" in paths


async def test_create_session_derives_full_grant(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path, lambda scope: DiagnosticModel())
    try:
        app = await host.application("one")
        session = await app.create_session("create", "prompt")
        # Standard engine drops delegation tools it cannot execute.
        assert set(session.tools) == ALL_BUILTIN_TOOLS - {
            "delegate_task", "check_delegation", "merge_delegations"
        }
        replay = await app.create_session("create", "prompt")
        assert replay.id == session.id and replay.tools == session.tools
        explicit = await app.create_session("explicit", "prompt", ("read",))
        assert explicit.tools == ("read",)
        deep = await app.create_session("deep", "prompt", engine="deep")
        assert set(deep.tools) == ALL_BUILTIN_TOOLS
        assert set(WEB_TOOLS) <= set(deep.tools)
        assert set(MUTATING_TOOLS) <= set(deep.tools)
    finally:
        await host.close()


async def test_deep_engine_grants_all_tools(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path, lambda scope: DiagnosticModel())
    try:
        app = await host.application("web")
        web = await app.create_session("web", "prompt", engine="deep")
        assert set(web.tools) == ALL_BUILTIN_TOOLS
    finally:
        await host.close()
