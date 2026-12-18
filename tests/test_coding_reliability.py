"""Regression coverage for coding tool boundaries and durable completion."""

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy import update
from test_atomic_tools import ScriptModel

from deep_harness.application.atomic_files import replace_text
from deep_harness.application.jobs import CreateJob
from deep_harness.application.tools import ToolGateway
from deep_harness.application.workspace import SearchFilesArgs, search_context, search_files
from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError
from deep_harness.infrastructure import schema as s
from deep_harness.runtime.models import LangChainModel


def test_crlf_fallback_preserves_bom_prefix_and_suffix():
    text = "\ufeffheader\r\nold\r\nkeep\r\nlast\r\n"
    assert replace_text(text, "old\nkeep", "new\nkeep") == text.replace("old", "new")
    assert replace_text(text, "\nold", "\nnew") == text.replace("old", "new")
    with pytest.raises(DomainError, match="unique"):
        replace_text("a\r\nb\r\na\r\nb", "a\nb", "c")


def test_search_continues_across_file_limit_and_inside_file(tmp_path):
    for index in range(200):
        (tmp_path / f"a{index:03}.py").write_bytes(b"x")
    nested = tmp_path / "z"
    nested.mkdir()
    (nested / "target.py").write_bytes(b"needle\nneedle\n")
    first = search_files(
        SearchFilesArgs(query="needle", max_results=1), lambda path: tmp_path / path
    )
    assert first["matches"] == [] and first["truncated_reason"] == "file_limit"
    second = search_files(
        SearchFilesArgs(query="needle", max_results=1, cursor=first["next_cursor"]),
        lambda path: tmp_path / path,
    )
    assert second["matches"] == [{"path": "z/target.py", "line": 1, "text": "needle"}]
    last = search_files(
        SearchFilesArgs(query="needle", max_results=1, cursor=second["next_cursor"]),
        lambda path: tmp_path / path,
    )
    assert last["matches"][0]["line"] == 2 and last["next_cursor"] is None
    with pytest.raises(DomainError, match="Cursor"):
        search_files(
            SearchFilesArgs(query="different", cursor=second["next_cursor"]),
            lambda path: tmp_path / path,
        )


async def test_failed_coding_report_keeps_changes_and_restart_only_finalizes(tmp_path):
    model = ScriptModel(
        calls=[
            {"name": "write", "args": {"path": "result.txt", "content": "written once"}},
            {"name": "terminal", "args": {"command": "echo verified"}},
        ]
    )

    def host_factory():
        return ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))

    host = host_factory()
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create",
            "Use tools",
            ("write", "terminal"),
            engine="deep",
            harness="coding",
            permission_mode="full",
            full_access_acknowledged=True,
        )
        admission = await app.submit(session.id, "send", "fix")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        assert result.status == "completed"
        report = json.loads(result.result)
        assert report["report_status"] == "markdown"
        assert report["summary"]
        assert report["execution_evidence"]["files"][0]["path"] == "result.txt"
        assert report["execution_evidence"]["commands"][0]["exit_code"] == 0
        async with app.store.transaction() as conn:
            await conn.execute(
                update(s.admissions)
                .where(s.admissions.c.id == admission.id)
                .values(status="started", result=None)
            )
        # Model a crash after all effects and report attempt were persisted.
        (tmp_path / "result.txt").write_text("operator changed")
    finally:
        await host.close()

    host = host_factory()
    try:
        app = await host.application("one")
        await app.wait_idle()
        recovered = await app.store.get_admission(admission.id, session.id)
        assert recovered.status == "completed"
        assert json.loads(recovered.result) == report
        assert (tmp_path / "result.txt").read_text() == "operator changed"
    finally:
        await host.close()


@pytest.mark.parametrize(
    ("engine", "outcome"),
    [("standard", "success"), ("deep", "success"), ("standard", "stale"), ("standard", "partial")],
)
async def test_patch_approval_preflight_and_per_file_receipts(
    tmp_path, monkeypatch, engine, outcome
):
    original = b"before\r\n"
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_bytes(original)
    changes = [
        {
            "path": name,
            "expected_sha256": hashlib.sha256(original).hexdigest(),
            "diff": f"--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-before\n+after\n",
        }
        for name in ("a.txt", "b.txt")
    ]
    calls = [{"name": "apply_patch", "args": {"files": changes}}]
    host = ProjectHost(
        tmp_path / "state", tmp_path, lambda _: LangChainModel(ScriptModel(calls=calls))
    )
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create",
            "Use patch",
            ("apply_patch",),
            engine=engine,
            permission_mode="auto",
        )
        admission = await app.submit(session.id, "send", "patch")
        await app.wait_idle()
        pending = (await app.sessions.status(session.id))["approvals"][0]
        assert not pending["proposal"]["reusable"]
        assert pending["proposal"]["arguments"]["files"] == changes
        assert (tmp_path / "a.txt").read_bytes() == original
        if outcome == "stale":
            (tmp_path / "b.txt").write_bytes(b"operator changed")
        if outcome == "partial":
            write_file = ToolGateway._write_patch_file

            def fail_second(self, target, patch):
                if patch.path == "b.txt":
                    raise OSError("mock write failure")
                write_file(self, target, patch)

            monkeypatch.setattr(ToolGateway, "_write_patch_file", fail_second)
        await app.approve(session.id, pending["id"], pending["generation"], "approve")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        events = await app.store.event_history(session.id)
        written = [row["payload"]["path"] for row in events if row["type"] == "patch.file_written"]
        assert (tmp_path / "a.txt").read_bytes() == (
            original if outcome == "stale" else b"after\r\n"
        )
        if outcome == "stale":
            assert "file_conflict" in result.result
            assert written == []
        elif outcome == "success":
            assert result.status == "completed"
            assert written == ["a.txt", "b.txt"]
            assert (tmp_path / "b.txt").read_bytes() == b"after\r\n"
        else:
            assert result.status == "unknown"
            assert written == ["a.txt"]
            assert (tmp_path / "b.txt").read_bytes() == original
    finally:
        await host.close()


async def test_job_accepts_final_verifier_after_failed_baseline_and_write(tmp_path):
    command = "echo verified"
    script = [
        {"name": "terminal", "args": {"command": "exit 1", "purpose": "reproduce"}},
        {"name": "write", "args": {"path": "result.txt", "content": "fixed"}},
        {"name": "terminal", "args": {"command": command, "purpose": "verify"}},
    ]

    class VerifyingModel(ScriptModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            result = super()._generate(messages, stop, run_manager, **kwargs)
            message = result.generations[0].message
            if not message.tool_calls:
                message.content = json.dumps(
                    {
                        "status": "complete",
                        "summary": "verified",
                        "artifacts": [],
                    }
                )
            return result

    host = ProjectHost(
        tmp_path / "state", tmp_path, lambda _: LangChainModel(VerifyingModel(calls=script))
    )
    try:
        app = await host.application("one")
        job = await app.create_job(
            CreateJob(
                request_id="job",
                goal="fix",
                stages=[
                    {
                        "title": "fix",
                        "goal": "reproduce and fix",
                        "acceptance": "verified",
                        "verify": True,
                        "verification_command": command,
                    }
                ],
            )
        )
        for name in ("terminal", "write", "terminal"):
            await app.wait_idle()
            stage = (await app.jobs.detail(job["id"]))["stages"][0]
            session_id = stage["session_id"]
            pending = (await app.sessions.status(session_id))["approvals"][0]
            assert pending["proposal"]["tool_name"] == name
            await app.approve(session_id, pending["id"], pending["generation"], "approve")
        await app.wait_idle()
        result = await app.jobs.detail(job["id"])
        assert result["status"] == "completed"
        verification = result["stages"][0]["verification"]
        assert verification["exit_code"] == 0
        assert verification["files"][0]["path"] == "result.txt"
    finally:
        await host.close()


@pytest.mark.parametrize("last_edit,expected", [(False, "passed"), (True, "stale")])
async def test_coding_diff_includes_shell_and_binds_verification_to_worktree(
    tmp_path, last_edit, expected
):
    if shutil.which("git") is None:
        pytest.skip("Git is required for the dirty-worktree fixture")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    await asyncio.to_thread(subprocess.run, ["git", "init", "-q", str(workspace)], check=True)
    (workspace / ".gitignore").write_text("*.generated\n", encoding="utf-8")
    (workspace / "existing.txt").write_bytes(b"operator's dirty worktree\n")
    (workspace / "remove.txt").write_bytes(b"remove this\n")
    await asyncio.to_thread(
        subprocess.run,
        ["git", "-C", str(workspace), "add", "existing.txt", "remove.txt"],
        check=True,
    )
    (workspace / "existing.txt").write_bytes(b"new operator edits not staged\n")
    calls = [
        {"name": "apply_patch", "args": {"files": [{
            "path": "remove.txt",
            "expected_sha256": hashlib.sha256(b"remove this\n").hexdigest(),
            "diff": "--- a/remove.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-remove this\n",
        }]}},
        {"name": "terminal", "args": {
            "command": "echo changed > shell.txt\necho ignored > cache.generated",
        }},
        {"name": "terminal", "args": {"command": "echo verified", "purpose": "verify"}},
    ]
    if last_edit:
        calls.append({"name": "write", "args": {"path": "late.txt", "content": "late"}})
    host = ProjectHost(
        tmp_path / "state", workspace, lambda _: LangChainModel(ScriptModel(calls=calls))
    )
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create", "Code", engine="deep", harness="coding",
            permission_mode="full", full_access_acknowledged=True,
        )
        admission = await app.submit(session.id, "run", "Make the change")
        await app.wait_idle()
        done = await app.store.get_admission(admission.id, session.id)
        assert done.status == "completed"
        evidence = json.loads(done.result)["execution_evidence"]
        changes = {row["path"]: row["status"] for row in evidence["workspace"]["files"]}
        assert changes == {
            "remove.txt": "deleted", "shell.txt": "added",
            **({"late.txt": "added"} if last_edit else {}),
        }
        assert "-remove this" in evidence["workspace"]["diff"]
        assert evidence["verification"]["status"] == expected
        events = await app.store.event_history(session.id, run_id=admission.id)
        assert any(
            row["type"] == "coding.command_output" and "verified" in row["payload"]["content"]
            for row in events
        )
        assert (workspace / "existing.txt").read_bytes() == b"new operator edits not staged\n"
    finally:
        await host.close()
    if not last_edit:
        result = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable, "-m", "deep_harness.cli",
                "--provider", "diagnostic",
                "--state-dir", str(tmp_path / "state"),
                "--workspace", str(workspace), "--profile", "one",
                "diff", session.id, admission.id,
            ],
            capture_output=True,
            check=True,
        )
        assert b"-remove this" in result.stdout


async def test_coding_markdown_answer_preserves_read_receipts_without_repair(tmp_path):
    class MarkdownModel(ScriptModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            result = super()._generate(messages, stop, run_manager, **kwargs)
            answer = result.generations[0].message
            if not answer.tool_calls:
                answer.content = "## Application entry\n\nThe configured entry is demo.main."
            return result

    (tmp_path / "entry.py").write_text("from demo import main\n", encoding="utf-8")
    model = MarkdownModel(calls=[{"name": "read", "args": {"path": "entry.py"}}])
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create", "Use tools", ("read",), engine="deep", harness="coding",
        )
        admission = await app.submit(session.id, "read", "Explain the application entry")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        report = json.loads(result.result)
        assert report["report_status"] == "markdown"
        assert report["summary"].endswith("demo.main.")
        assert report["evidence"][0]["source"] == "entry.py:1-1"
        assert report["changes"] == report["tests"] == []
        events = await app.store.event_history(session.id)
        assert sum(event["type"] == "model.started" for event in events) == 2
    finally:
        await host.close()


class ArchitectureMarkdownModel(ScriptModel):
    """Reads after a listing, then answers directly in Markdown with a Mermaid diagram."""

    from pydantic import Field

    bound: list[set[str]] = Field(default_factory=list)
    finalizing_messages: list[list] = Field(default_factory=list)

    def __init__(self):
        super().__init__(calls=[])

    def bind_tools(self, tools, **kwargs):
        self.bound.append({
            getattr(tool, "name", None) or tool.get("name") for tool in tools
        })
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if str(messages[-1].content).startswith("Give the final coding report now"):
            self.finalizing_messages.append(list(messages))
        results = [message for message in messages if message.type == "tool"]
        if len(results) == 0:
            answer = AIMessage(content="", tool_calls=[{
                "id": "list-1", "name": "list_files", "args": {"path": "."},
            }])
        elif len(results) == 1:
            answer = AIMessage(content="", tool_calls=[{
                "id": "read-1", "name": "read_files",
                "args": {"files": [{"path": "README.md"}, {"path": "main.py"}]},
            }])
        else:
            answer = AIMessage(
                content="# 项目架构\n\n```mermaid\nflowchart TB\n  CLI --> Core\n```\n\n"
                        "入口在 `main.py`。"
            )
        return ChatResult(generations=[ChatGeneration(message=answer)])


async def test_architecture_request_reads_after_listing_and_keeps_markdown_answer(tmp_path):
    (tmp_path / "README.md").write_text("# Demo\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("print('hi')\n", encoding="utf-8")
    model = ArchitectureMarkdownModel()
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create", "Architecture analysis", engine="deep", harness="coding",
        )
        admission = await app.submit(session.id, "arch", "全面分析项目，绘制出项目的架构图")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        assert result.status == "completed", result.result
        report = json.loads(result.result)
        assert report["report_status"] == "markdown"
        assert "```mermaid" in report["summary"]
        assert "CLI --> Core" in report["summary"]
        sources = [row["source"] for row in report["evidence"]]
        assert any(source.startswith("README.md") for source in sources)
        assert any(source.startswith("main.py") for source in sources)
        # The first read after the listing executed instead of being refused.
        history = await app.store.history(session.id, admission_id=admission.id)
        tool_contents = [row["content"] for row in history if row["role"] == "tool"]
        assert not any("deliverable_write_required" in text for text in tool_contents)
        assert any("README.md" in text for text in tool_contents)
        # No tool narrowing: read tools remained visible on every model call.
        assert model.bound and all(
            {"read_files", "list_files", "write"} <= tools for tools in model.bound
        )
    finally:
        await host.close()


async def test_truncated_markdown_answer_is_kept_and_flagged(tmp_path):
    class TruncatedModel(ScriptModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if not any(message.type == "tool" for message in messages):
                answer = AIMessage(content="", tool_calls=[{
                    "id": "c1", "name": "read", "args": {"path": "main.py"},
                }])
            else:
                answer = AIMessage(
                    content="# 结论\n\n```mermaid\nflowchart TB\n  A --> B\n```",
                    response_metadata={"done_reason": "length"},
                )
            return ChatResult(generations=[ChatGeneration(message=answer)])

    (tmp_path / "main.py").write_text("def greet():\n    return 1\n", encoding="utf-8")
    model = TruncatedModel(calls=[])
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create", "Architecture analysis", engine="deep", harness="coding",
        )
        admission = await app.submit(session.id, "arch", "全面分析项目，绘制出项目的架构图")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        assert result.status == "completed", result.result
        report = json.loads(result.result)
        assert report["report_status"] == "markdown"
        assert "A --> B" in report["summary"]
        async with app.store.engine.connect() as conn:
            rows = (
                await conn.execute(
                    s.model_receipts.select().where(
                        s.model_receipts.c.admission_id == admission.id
                    )
                )
            ).mappings().all()
        assert any(
            (row["response"].get("response_metadata") or {}).get("harness_truncated") is True
            for row in rows
        )
    finally:
        await host.close()


def test_editor_focus_reaches_cli_without_reading_outside_workspace(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "entry.py").write_text("value = 1", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("outside", encoding="utf-8")
    command = [
        sys.executable, "-m", "deep_harness.cli", "--state-dir", str(tmp_path / "state"),
        "--workspace", str(project), "--provider", "diagnostic", "chat", "Explain this",
    ]
    focused = subprocess.run(
        [*command, "--focus", str(project / "entry.py"), "--focus-line", "1"],
        capture_output=True, encoding="utf-8", timeout=30,
    )
    assert focused.returncode == 0, focused.stderr
    assert '"path": "entry.py", "line": 1' in json.loads(focused.stdout)["text"]
    rejected = subprocess.run(
        [*command, "--focus", str(outside)], capture_output=True, encoding="utf-8", timeout=30,
    )
    assert rejected.returncode == 2
    assert "existing file within the workspace" in rejected.stderr


def test_search_context_ranks_symbol_and_restricts_candidates(tmp_path):
    folder = tmp_path / "src"
    folder.mkdir()
    (folder / "consumer.py").write_text("from needle import needle\n", encoding="utf-8")
    (folder / "needle.py").write_text("def needle():\n    return 5\n", encoding="utf-8")
    (tmp_path / "outside.py").write_text("def needle(): pass\n", encoding="utf-8")

    def workspace(path):
        return tmp_path / path

    def candidate(path):
        resolved = workspace(path)
        if not resolved.is_relative_to(folder):
            raise DomainError("path_denied", "Outside scoped search")
        return resolved

    args = SearchFilesArgs(path="src", query="needle")
    search = search_files(args, workspace, candidate)
    assert [row["path"] for row in search["matches"]] == ["src/consumer.py", "src/needle.py"]
    context = search_context(args, search["matches"], workspace, candidate)
    assert [row["path"] for row in context] == ["src/needle.py", "src/consumer.py"]
    assert context[0]["sha256"] and context[0]["first_line"] == 1
    assert "return 5" in context[0]["content"]
