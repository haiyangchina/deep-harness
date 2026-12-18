"""Generated deliverables go under the project output directory with timestamped names."""

import json
import re
from datetime import datetime
from pathlib import Path

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import ValidationError

from deep_harness.application.capabilities import ALL_BUILTIN_TOOLS
from deep_harness.application.outputs import (
    OutputArgs,
    output_directory,
    slugify,
    split_name,
    write_output,
)
from deep_harness.application.permissions import classify
from deep_harness.application.tools import TOOL_ARGUMENTS
from deep_harness.application.workspace import DELIVERABLE_GUIDE, SKIP_DIRECTORIES
from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError, ProfileScope, ToolCall
from deep_harness.runtime.models import LangChainModel

STAMP = datetime(2026, 12, 18, 21, 32, 20)


def resolver(workspace: Path):
    def resolve(name):
        target = (workspace / name).resolve()
        if not target.is_relative_to(workspace.resolve()):
            raise DomainError("path_denied", "Path is outside the workspace")
        return target

    return resolve


def test_slug_and_name_normalization():
    assert slugify("Project Architecture") == "project-architecture"
    assert slugify("项目 架构图!!") == "项目-架构图"
    assert slugify("///") == "output"
    assert slugify("a" * 200) and len(slugify("a" * 200)) <= 80
    # Directories, disallowed suffixes and model-supplied timestamps cannot escape or duplicate.
    assert split_name("../docs/Report.MD") == ("Report", ".md")
    assert split_name("notes.py") == ("notes.py", ".md")
    assert split_name("report-20261218-213220.md") == ("report", ".md")
    assert split_name("20261218-213220-report.md") == ("report", ".md")
    assert split_name("page.HTML") == ("page", ".html")
    assert split_name("导出文档") == ("导出文档", ".md")


@pytest.mark.parametrize(
    "name,expected",
    [
        ("project-architecture.md", "outputs/project-architecture-20261218-213220.md"),
        ("../escape.md", "outputs/escape-20261218-213220.md"),
        ("..\\escape.md", "outputs/escape-20261218-213220.md"),
        ("项目架构图", "outputs/项目架构图-20261218-213220.md"),
        ("report-20261218-213220.md", "outputs/report-20261218-213220.md"),
        ("notes.txt", "outputs/notes-20261218-213220.txt"),
        ("notes.py", "outputs/notes-py-20261218-213220.md"),
    ],
)
def test_write_output_uses_output_directory_and_timestamp(tmp_path, name, expected):
    workspace = tmp_path.resolve()
    payload = write_output(
        OutputArgs(name=name, content="# Body\n"), workspace, resolver(workspace), now=STAMP
    )
    assert payload["path"] == expected
    assert payload["output_dir"] == "outputs"
    assert payload["bytes_written"] == len(b"# Body\n")
    target = workspace / expected
    assert target.read_text(encoding="utf-8") == "# Body\n"
    assert re.fullmatch(r"[0-9a-f]{64}", payload["sha256"])
    assert target.resolve().is_relative_to(workspace / "outputs")


def test_same_second_collision_gets_suffix_without_overwriting(tmp_path):
    workspace = tmp_path.resolve()
    arguments = OutputArgs(name="project-architecture.md", content="first")
    first = write_output(arguments, workspace, resolver(workspace), now=STAMP)
    second = write_output(
        OutputArgs(name="project-architecture.md", content="second"),
        workspace,
        resolver(workspace),
        now=STAMP,
    )
    third = write_output(
        OutputArgs(name="project-architecture.md", content="third"),
        workspace,
        resolver(workspace),
        now=STAMP,
    )
    assert first["path"] == "outputs/project-architecture-20261218-213220.md"
    assert second["path"] == "outputs/project-architecture-20261218-213220-2.md"
    assert third["path"] == "outputs/project-architecture-20261218-213220-3.md"
    assert (workspace / first["path"]).read_text(encoding="utf-8") == "first"
    assert (workspace / second["path"]).read_text(encoding="utf-8") == "second"


def test_arguments_forbid_path_and_extra_fields():
    with pytest.raises(ValidationError):
        OutputArgs.model_validate(
            {"name": "a.md", "content": "x", "path": "src/evil.py"}
        )
    with pytest.raises(ValidationError):
        OutputArgs.model_validate({"name": "a.md", "content": "x", "expected_sha256": "0" * 64})


def test_output_directory_must_stay_inside_workspace(tmp_path):
    workspace = tmp_path.resolve()
    root, configured = output_directory(workspace, resolver(workspace))
    assert root == workspace / "outputs"
    assert configured == "outputs"
    assert "outputs" in SKIP_DIRECTORIES


def test_output_tool_registered_in_capabilities_and_permissions(tmp_path):
    assert "write_output" in TOOL_ARGUMENTS
    assert "write_output" in ALL_BUILTIN_TOOLS
    workspace = tmp_path.resolve()
    scope = ProfileScope("p", workspace, workspace, workspace / ".state")
    call = ToolCall("id", "write_output", {"name": "a.md", "content": "x"})
    key, reason = classify(call, scope, resolver(workspace))
    assert key == "file_write:workspace"
    assert "write_output" in DELIVERABLE_GUIDE and "outputs/" in DELIVERABLE_GUIDE


class OutputModel(BaseChatModel):
    calls: list[dict]

    @property
    def _llm_type(self):
        return "output-tool-test"

    def bind_tools(self, tools, **kwargs):
        return self

    def _get_ls_params(self, stop=None, **kwargs):
        return {"ls_provider": "harness-test", "ls_model_name": "output"}

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        results = [message.content for message in messages if message.type == "tool"]
        if len(results) < len(self.calls):
            call = {**self.calls[len(results)], "id": f"step-{len(results)}"}
            answer = AIMessage(content="", tool_calls=[call])
        else:
            answer = AIMessage(content=json.dumps(results))
        return ChatResult(generations=[ChatGeneration(message=answer)])


async def test_write_output_runs_through_gateway_and_registers_deliverable(tmp_path):
    content = "# Arch\n\n```mermaid\nflowchart TB\n```\n"
    calls = [
        {
            "name": "write_output",
            "args": {"name": "project-architecture.md", "content": content},
        }
    ]
    host = ProjectHost(
        tmp_path / "state",
        tmp_path,
        lambda scope: LangChainModel(OutputModel(calls=calls)),
        upload_limit=64 * 1024,
    )
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create", "Output the report as markdown", ("write_output", "read")
        )
        admission = await app.submit(session.id, "send", "save it")
        await app.wait_idle()
        pending = await app.store.get_admission(admission.id, session.id)
        assert pending.status == "waiting_approval"
        status = await app.sessions.status(session.id)
        review = status["approvals"][0]
        assert review["proposal"]["tool_name"] == "write_output"
        await app.approve(session.id, review["id"], pending.generation, "approve")
        await app.wait_idle()
        done = await app.store.get_admission(admission.id, session.id)
        assert done.status == "completed"
        outputs = [json.loads(value) for value in json.loads(done.result)]
        payload = outputs[0]
        assert re.fullmatch(
            r"outputs/project-architecture-\d{8}-\d{6}\.md", payload["path"]
        )
        target = tmp_path / payload["path"]
        assert target.read_text(encoding="utf-8").startswith("# Arch")
        rows = await app.deliverables(session.id)
        assert len(rows) == 1 and rows[0]["origin"] == "deliverable"
        assert rows[0]["workspace_path"] == payload["path"]
    finally:
        await host.close()
