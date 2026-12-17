"""Regression coverage for coding tool boundaries and durable completion."""

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys

import pytest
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
            {"name": "bash", "args": {"command": "echo verified"}},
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
            ("write", "bash"),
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
        assert report["report_status"] == "unavailable"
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
        {"name": "bash", "args": {"command": "exit 1", "purpose": "reproduce"}},
        {"name": "write", "args": {"path": "result.txt", "content": "fixed"}},
        {"name": "bash", "args": {"command": command, "purpose": "verify"}},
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
        for name in ("bash", "write", "bash"):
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
        {"name": "bash", "args": {
            "command": "echo changed > shell.txt\necho ignored > cache.generated",
        }},
        {"name": "bash", "args": {"command": "echo verified", "purpose": "verify"}},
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


async def test_project_instructions_wait_for_approval_and_follow_ancestor_order(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "AGENTS.md").write_text("root guidance", encoding="utf-8")
    (tmp_path / "pkg" / "AGENTS.md").write_text("package guidance", encoding="utf-8")
    calls = [{"name": "project_instructions", "args": {"path": "pkg/new.py"}}]
    host = ProjectHost(
        tmp_path / "state", tmp_path, lambda _: LangChainModel(ScriptModel(calls=calls))
    )
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Code", engine="deep", harness="coding")
        admission = await app.submit(session.id, "run", "Read the project guides")
        await app.wait_idle()
        pending = (await app.sessions.status(session.id))["approvals"][0]
        assert pending["proposal"]["scope_key"] == "sensitive:path"
        await app.approve(session.id, pending["id"], pending["generation"], "approve")
        await app.wait_idle()
        history = await app.store.history(session.id, admission_id=admission.id)
        evidence = json.loads(next(row["content"] for row in history if row["role"] == "tool"))
        assert [(item["scope"], item["text"]) for item in evidence["files"]] == [
            (".", "root guidance"), ("pkg", "package guidance"),
        ]
    finally:
        await host.close()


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


async def test_coding_requires_current_scoped_instructions_before_editing(tmp_path):
    (tmp_path / "AGENTS.md").write_text("Root rules", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "AGENTS.md").write_text("Package rules", encoding="utf-8")
    model = ScriptModel(calls=[
        {"name": "write", "args": {"path": "pkg/result.txt", "content": "too early"}},
        {"name": "project_instructions", "args": {"path": "pkg/result.txt"}},
        {"name": "write", "args": {"path": "pkg/result.txt", "content": "after instructions"}},
    ])
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: LangChainModel(model))
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create", "Use tools", ("write", "project_instructions"),
            engine="deep", harness="coding", permission_mode="full", full_access_acknowledged=True,
        )
        admission = await app.submit(session.id, "edit", "Create the requested file")
        await app.wait_idle()
        result = await app.store.get_admission(admission.id, session.id)
        assert result.status == "completed"
        history = await app.store.history(session.id, admission_id=admission.id)
        tool_results = [row["content"] for row in history if row["role"] == "tool"]
        assert tool_results[0].startswith("Tool refused [project_instructions_required]")
        assert [row["path"] for row in json.loads(tool_results[1])["files"]] == [
            "AGENTS.md", "pkg/AGENTS.md",
        ]
        assert (tmp_path / "pkg" / "result.txt").read_text() == "after instructions"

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
