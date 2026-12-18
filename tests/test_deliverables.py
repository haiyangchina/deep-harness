"""Markdown deliverables are registered from ordinary file-tool writes."""

import hashlib

import httpx
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field
from sqlalchemy import text

from deep_harness.application.instance import InstanceHost
from deep_harness.application.instance_config import InstanceSettings
from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError
from deep_harness.infrastructure.artifacts import ArtifactStore
from deep_harness.infrastructure.store import BusinessStore
from deep_harness.runtime.models import DiagnosticModel, LangChainModel
from deep_harness.transports.web import create_web_api


class WriteModel(DiagnosticModel):
    def __init__(self, path):
        self.path = path
        self.calls = 0
        self.pending = None

    async def complete(self, prompt, messages, tools):
        if self.pending is not None:
            content = self.pending
            self.pending = None
            payload = __import__("json").loads(messages[-1]["content"])
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": f"write-{self.calls}",
                    "name": "write",
                    "args": {
                        "path": self.path,
                        "content": content,
                        "expected_sha256": payload["sha256"],
                    },
                }],
            }
        if messages[-1]["role"] == "tool":
            return {"role": "assistant", "content": "Saved the document."}
        self.calls += 1
        content = f"# Version {self.calls}\n\nbody {self.calls}\n"
        if "two" in messages[-1]["content"]:
            self.pending = content
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": f"read-{self.calls}",
                    "name": "read",
                    "args": {"path": self.path},
                }],
            }
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": f"write-{self.calls}",
                "name": "write",
                "args": {"path": self.path, "content": content},
            }],
        }


class ArchitectureModel(BaseChatModel):
    """Reads twice, then writes the requested architecture document."""

    bound: list = Field(default_factory=list)

    @property
    def _llm_type(self):
        return "deliverable-guard-test"

    def _get_ls_params(self, stop=None, **kwargs):
        return {"ls_provider": "harness-test", "ls_model_name": "architecture"}

    def bind_tools(self, tools, **kwargs):
        self.bound.append([
            getattr(tool, "name", None) or tool.get("name") for tool in tools
        ])
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        results = [message for message in messages if message.type == "tool"]
        if len(results) == 0:
            answer = AIMessage(content="", tool_calls=[{
                "id": "list-1", "name": "list_files", "args": {"path": "."},
            }])
        elif len(results) == 1:
            answer = AIMessage(content="", tool_calls=[{
                "id": "read-1", "name": "read_files",
                "args": {"files": [{"path": "README.md"}]},
            }])
        elif len(results) == 2:
            answer = AIMessage(content="", tool_calls=[{
                "id": "write-1", "name": "write",
                "args": {
                    "path": "project-architecture.md",
                    "content": "# Architecture\n\n```mermaid\nflowchart TB\n  API --> App\n```\n",
                },
            }])
        else:
            answer = AIMessage(content="Saved project-architecture.md.")
        return ChatResult(generations=[ChatGeneration(message=answer)])


class EditModel(DiagnosticModel):
    def __init__(self, path, expected):
        self.path = path
        self.expected = expected

    async def complete(self, prompt, messages, tools):
        if messages[-1]["role"] == "tool":
            return {"role": "assistant", "content": "Edited."}
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "edit-1",
                "name": "edit",
                "args": {
                    "path": self.path,
                    "old_text": "old",
                    "new_text": "new",
                    "expected_sha256": self.expected,
                },
            }],
        }


async def test_write_registers_deliverable_and_versions_without_changing_tool_result(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    model = WriteModel("docs/plan.md")
    host = ProjectHost(tmp_path / "state", workspace, lambda scope: model, upload_limit=64 * 1024)
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create",
            "Save markdown",
            ("read", "write"),
            permission_mode="full",
            full_access_acknowledged=True,
        )
        first = await app.submit(session.id, "first", "Write version one")
        await app.wait_idle()
        done = await app.store.get_admission(first.id, session.id)
        assert done.status == "completed"
        result = done.result or ""
        assert result == "Saved the document."

        rows = await app.deliverables(session.id)
        assert len(rows) == 1
        row = rows[0]
        content = (workspace / "docs" / "plan.md").read_bytes()
        assert row["origin"] == "deliverable"
        assert row["kind"] == "text/markdown"
        assert row["workspace_path"] == "docs/plan.md"
        assert row["source_path"] == str((workspace / "docs" / "plan.md").resolve())
        assert row["root_kind"] == "workspace"
        assert row["run_id"] == first.id
        assert row["tool_call_id"] == "write-1"
        assert row["versions"] == 1
        assert row["sha256"] == hashlib.sha256(content).hexdigest()
        assert await app.deliverable_text(row["id"]) == content.decode("utf-8")
        assert (app.artifacts.root / row["id"]).read_bytes() == content

        history = await app.store.event_history(session.id, after=0)
        ready = [event for event in history if event["type"] == "artifact.ready"
                 and event["payload"].get("origin") == "deliverable"]
        assert ready and ready[0]["payload"]["workspace_path"] == "docs/plan.md"
        assert ready[0]["payload"]["artifact_id"] == row["id"]

        second = await app.submit(session.id, "second", "Write version two")
        await app.wait_idle()
        assert (await app.store.get_admission(second.id, session.id)).status == "completed"
        rows = await app.deliverables(session.id)
        assert len(rows) == 2
        assert {item["versions"] for item in rows} == {2}
        assert rows[0]["sha256"] == hashlib.sha256(
            (workspace / "docs" / "plan.md").read_bytes()
        ).hexdigest()
        assert "Version 2" in await app.deliverable_text(rows[0]["id"])
        # Duplicate registration for the same run/tool-call target is idempotent.
        again = await app.artifacts.publish_deliverable(
            session.id,
            run_id=first.id,
            tool_call_id="write-1",
            name="plan.md",
            kind="text/markdown",
            workspace_path="docs/plan.md",
            source_path=row["source_path"],
            root_kind="workspace",
            content=b"duplicate",
        )
        assert again["id"] == row["id"]
        assert len(await app.deliverables(session.id)) == 2
    finally:
        await host.close()


async def test_architecture_request_offers_write_and_registers_mermaid_deliverable(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "README.md").write_text("# Demo\n", encoding="utf-8")
    model = ArchitectureModel()
    host = ProjectHost(
        tmp_path / "state", workspace, lambda scope: LangChainModel(model),
        upload_limit=64 * 1024,
    )
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create",
            "Analyze the project architecture",
            ("read", "read_files", "list_files", "write"),
            engine="deep",
            harness="unified",
            permission_mode="full",
            full_access_acknowledged=True,
        )
        admission = await app.submit(session.id, "arch", "详细分析项目，给出项目的整体架构")
        await app.wait_idle()
        done = await app.store.get_admission(admission.id, session.id)
        assert done.status == "completed", done.result
        # The deliverable nudge never narrows the tool list: the write tool stays
        # available on every model call so the model can save the document early.
        assert model.bound and all("write" in names for names in model.bound), model.bound
        rows = await app.deliverables(session.id)
        assert len(rows) == 1
        row = rows[0]
        assert row["origin"] == "deliverable"
        assert row["workspace_path"] == "project-architecture.md"
        assert row["tool_call_id"] == "write-1"
        text = await app.deliverable_text(row["id"])
        assert "```mermaid" in text
        assert (workspace / "project-architecture.md").read_text(encoding="utf-8") == text
    finally:
        await host.close()


async def test_edit_creates_new_version_and_non_whitelisted_files_are_ignored(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    note = workspace / "notes.md"
    note.write_text("old body", encoding="utf-8")
    expected = hashlib.sha256(note.read_bytes()).hexdigest()
    model = EditModel("notes.md", expected)
    host = ProjectHost(tmp_path / "state", workspace, lambda scope: model, upload_limit=64 * 1024)
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create",
            "Edit markdown",
            ("edit",),
            permission_mode="full",
            full_access_acknowledged=True,
        )
        admission = await app.submit(session.id, "edit", "Edit the notes")
        await app.wait_idle()
        assert (await app.store.get_admission(admission.id, session.id)).status == "completed"
        rows = await app.deliverables(session.id)
        assert len(rows) == 1
        assert rows[0]["name"] == "notes.md"
        assert "new body" in await app.deliverable_text(rows[0]["id"])

        script = WriteModel("script.py")
        host2 = ProjectHost(
            tmp_path / "state2", workspace, lambda scope: script, upload_limit=64 * 1024
        )
        try:
            app2 = await host2.application("one")
            session2 = await app2.create_session(
                "create",
                "Write python",
                ("write",),
                permission_mode="full",
                full_access_acknowledged=True,
            )
            run = await app2.submit(session2.id, "py", "Write a script")
            await app2.wait_idle()
            assert (await app2.store.get_admission(run.id, session2.id)).status == "completed"
            assert await app2.deliverables(session2.id) == []
        finally:
            await host2.close()
    finally:
        await host.close()


async def test_deliverable_http_routes_and_cross_session_access(tmp_path):
    workspace = tmp_path / "reference"
    workspace.mkdir()
    settings = InstanceSettings.model_validate({
        "workspaces": {"reference": {"path": workspace}},
        "models": {"one": {
            "adapter": "diagnostic", "model": "one", "capabilities": ["text", "tool_calls"],
        }},
        "default_workspace": "reference",
        "default_model": "one",
    })
    host = InstanceHost(settings, tmp_path / "state", model_factory=lambda entry: DiagnosticModel())
    api = create_web_api(host, assets=None)
    base = "/api/v1/workspaces/reference"
    try:
        async with api.router.lifespan_context(api):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api), base_url="http://localhost"
            ) as client:
                created = await client.post(f"{base}/sessions", json={"request_id": "create"})
                assert created.status_code == 200, created.text
                session_id = created.json()["id"]
                app = await host.application("reference")
                row = await app.artifacts.publish_deliverable(
                    session_id,
                    run_id="run-1",
                    tool_call_id="call-1",
                    name="summary.md",
                    kind="text/markdown",
                    workspace_path="docs/summary.md",
                    source_path=str(workspace / "docs" / "summary.md"),
                    root_kind="workspace",
                    content="# 摘要\n".encode(),
                )
                listed = await client.get(f"{base}/sessions/{session_id}/deliverables")
                assert listed.status_code == 200, listed.text
                rows = listed.json()
                assert [item["id"] for item in rows] == [row["id"]]
                assert rows[0]["origin"] == "deliverable"
                raw = await client.get(f"{base}/deliverables/{row['id']}/raw")
                assert raw.status_code == 200
                assert raw.text == "# 摘要\n"
                assert raw.headers["content-type"].startswith("text/plain")
                assert raw.headers["cache-control"] == "no-store"
                assert raw.headers["x-content-type-options"] == "nosniff"
                download = await client.get(f"{base}/artifacts/{row['id']}")
                assert download.status_code == 200
                assert download.content == "# 摘要\n".encode()
                missing = await client.get(f"{base}/sessions/unknown/deliverables")
                assert missing.status_code == 404
                bad = await client.get(f"{base}/deliverables/{'0' * 32}/raw")
                assert bad.status_code == 404
                # Uploaded attachments are not deliverables.
                attachment = await app.artifacts.publish_text(
                    type("Admission", (), {"id": "run-1", "session_id": session_id})(),
                    "plain",
                    "result.md",
                    "text/markdown",
                )
                crossed = await client.get(f"{base}/deliverables/{attachment['id']}/raw")
                assert crossed.status_code == 404
    finally:
        await host.close()


async def test_old_artifact_table_requires_new_state_directory(tmp_path):
    store = BusinessStore(tmp_path / "profile", "default")
    await store.open()
    try:
        async with store.engine.begin() as conn:
            await conn.execute(text(
                "CREATE TABLE artifacts ("
                "id VARCHAR PRIMARY KEY, session_id VARCHAR NOT NULL, run_id VARCHAR, "
                "name VARCHAR NOT NULL, kind VARCHAR NOT NULL, status VARCHAR NOT NULL, "
                "size INTEGER NOT NULL, sha256 VARCHAR NOT NULL, created_at INTEGER NOT NULL)"
            ))
        artifacts = ArtifactStore(store, 4096)
        with pytest.raises(DomainError) as caught:
            await artifacts.open()
        assert caught.value.code == "artifact_schema"
    finally:
        await store.close()
