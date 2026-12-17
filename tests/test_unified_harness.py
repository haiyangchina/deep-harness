"""Unified harness: one tier, full tool grant, no read-only mode."""

import pytest
from test_atomic_tools import ScriptModel

from deep_harness.application.capabilities import ALL_BUILTIN_TOOLS, derive_grants
from deep_harness.application.harness_spec import normalize_harness
from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import is_coding_like
from deep_harness.runtime.models import LangChainModel


@pytest.mark.parametrize("legacy", ["coding", "research", "research_web", "general", None])
def test_legacy_names_normalize_to_unified(legacy):
    if legacy == "general":
        assert normalize_harness(legacy) == "general"  # diagnostic escape hatch
    else:
        assert normalize_harness(legacy) == "unified"
    assert is_coding_like(normalize_harness(legacy)) == (legacy != "general")


def test_all_builtin_tools_granted_without_selection():
    for harness in ("unified", "research", "coding"):
        assert set(derive_grants(harness)) == ALL_BUILTIN_TOOLS


async def test_unified_session_gets_full_tool_set(tmp_path):
    host = ProjectHost(
        tmp_path / "state", tmp_path, lambda scope: LangChainModel(ScriptModel(calls=[]))
    )
    try:
        app = await host.application("one")
        session = await app.create_session("create", "task", engine="deep", harness="unified")
        assert set(session.tools) == ALL_BUILTIN_TOOLS
        assert session.harness == "unified"
    finally:
        await host.close()
