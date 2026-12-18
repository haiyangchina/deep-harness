"""Workspace project instructions are auto-loaded context, never a write gate."""

from pydantic import Field
from test_atomic_tools import ScriptModel

from deep_harness.application.config import ContextSettings
from deep_harness.application.project_instructions import (
    load_project_instructions,
    render_project_instructions,
    with_project_instructions,
)
from deep_harness.bootstrap import ProjectHost
from deep_harness.runtime.models import DiagnosticModel, LangChainModel


class PromptScriptModel(ScriptModel):
    prompts: list[str] = Field(default_factory=list)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        for message in messages:
            if message.type == "system":
                self.prompts.append(str(message.content))
        return super()._generate(messages, stop, run_manager, **kwargs)


class PromptObservedModel(DiagnosticModel):
    def __init__(self):
        self.prompts: list[str] = []

    async def complete(self, prompt, messages, tools):
        self.prompts.append(prompt)
        return await super().complete(prompt, messages, tools)


def _resolve(root):
    return lambda path: (root / path).resolve()


async def test_deep_runtime_auto_loads_root_instructions_and_write_succeeds(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "AGENTS.md").write_text("ROOT-RULE-SENTINEL", encoding="utf-8")
    (root / "pkg").mkdir()
    (root / "pkg" / "AGENTS.md").write_text("PKG-RULE-SENTINEL", encoding="utf-8")
    model = PromptScriptModel(calls=[
        {
            "name": "write",
            "args": {"path": "PROJECT_ARCHITECTURE_ANALYSIS.md", "content": "# report\n"},
        },
        {"name": "read_files", "args": {"files": [{"path": "pkg/AGENTS.md"}]}},
    ])
    host = ProjectHost(tmp_path / "state", root, lambda _: LangChainModel(model))
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create", "Use tools", engine="deep", harness="coding",
            permission_mode="full", full_access_acknowledged=True,
        )
        assert "project_instructions" not in session.tools
        assert "write" in session.tools
        admission = await app.submit(session.id, "export", "Write the analysis to markdown")
        await app.wait_idle()
        done = await app.store.get_admission(admission.id, session.id)
        assert done.status == "completed", done.result
        written = root / "PROJECT_ARCHITECTURE_ANALYSIS.md"
        assert written.read_text(encoding="utf-8") == "# report\n"
        assert model.prompts and "ROOT-RULE-SENTINEL" in model.prompts[0]
        assert "PKG-RULE-SENTINEL" not in model.prompts[0]
        history = await app.store.history(session.id, admission_id=admission.id)
        tool_rows = [row["content"] for row in history if row["role"] == "tool"]
        assert not any("project_instructions_required" in row for row in tool_rows)
        assert any("PKG-RULE-SENTINEL" in row for row in tool_rows)
    finally:
        await host.close()


async def test_next_admission_reloads_updated_root_instructions(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "AGENTS.md").write_text("FIRST-RULE-SENTINEL", encoding="utf-8")
    model = PromptScriptModel(calls=[])
    host = ProjectHost(tmp_path / "state", root, lambda _: LangChainModel(model))
    try:
        app = await host.application("one")
        session = await app.create_session(
            "create", "Answer briefly", ("read",), engine="deep", harness="coding",
        )
        first = await app.submit(session.id, "one", "first turn")
        await app.wait_idle()
        assert (await app.store.get_admission(first.id, session.id)).status == "completed"
        assert "FIRST-RULE-SENTINEL" in model.prompts[0]
        (root / "AGENTS.md").write_text("SECOND-RULE-SENTINEL", encoding="utf-8")
        second = await app.submit(session.id, "two", "second turn")
        await app.wait_idle()
        assert (await app.store.get_admission(second.id, session.id)).status == "completed"
        assert "SECOND-RULE-SENTINEL" in model.prompts[-1]
        assert "FIRST-RULE-SENTINEL" not in model.prompts[-1]
    finally:
        await host.close()


async def test_standard_runtime_and_compaction_keep_project_instructions(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "AGENTS.md").write_text("ROOT-GUIDE-SENTINEL", encoding="utf-8")
    model = PromptObservedModel()
    host = ProjectHost(
        tmp_path / "state", root, lambda _: model,
        context_settings=ContextSettings(max_context_characters=6000),
    )
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Compact context", tools=())
        for ordinal in range(6):
            admission = await app.submit(session.id, f"msg-{ordinal}", "x" * 700)
            await app.wait_idle()
            assert (await app.store.get_admission(admission.id, session.id)).status == "completed"
        assert all("ROOT-GUIDE-SENTINEL" in prompt for prompt in model.prompts)
        events = await app.store.event_history(session.id)
        assert any(row["type"] == "context.compacted" for row in events)
        (root / "AGENTS.md").write_text("UPDATED-GUIDE-SENTINEL", encoding="utf-8")
        admission = await app.submit(session.id, "msg-last", "latest")
        await app.wait_idle()
        assert (await app.store.get_admission(admission.id, session.id)).status == "completed"
        assert "UPDATED-GUIDE-SENTINEL" in model.prompts[-1]
    finally:
        await host.close()


def test_load_project_instructions_preserves_ancestor_order_and_degrades(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "pkg").mkdir()
    (root / "AGENTS.md").write_text("root guidance", encoding="utf-8")
    (root / "pkg" / "AGENTS.md").write_text("package guidance", encoding="utf-8")
    payload = load_project_instructions(root, _resolve(root), target="pkg/new.py")
    assert [(item["path"], item["scope"], item["text"]) for item in payload["files"]] == [
        ("AGENTS.md", ".", "root guidance"),
        ("pkg/AGENTS.md", "pkg", "package guidance"),
    ]
    assert payload["incomplete"] is False
    assert payload["digest"]


def test_root_instructions_only_are_auto_loaded(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "AGENTS.md").write_text("root guidance", encoding="utf-8")
    (root / "pkg").mkdir()
    (root / "pkg" / "AGENTS.md").write_text("package guidance", encoding="utf-8")
    prompt = with_project_instructions("base prompt", root, _resolve(root))
    assert "base prompt" in prompt and "root guidance" in prompt
    assert "package guidance" not in prompt


def test_oversized_and_non_utf8_instructions_degrade_without_blocking(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "AGENTS.md").write_text("0123456789ABCDEF", encoding="utf-8")
    monkeypatch.setattr(
        "deep_harness.application.project_instructions.number", lambda key: 10
    )
    payload = load_project_instructions(root, _resolve(root))
    assert payload["incomplete"] is True
    assert payload["files"][0]["text"] == "0123456789"
    rendered = render_project_instructions(payload)
    assert "truncated" in rendered and "0123456789" in rendered
    (root / "AGENTS.md").write_bytes(b"\xff\xfe\x00")
    payload = load_project_instructions(root, _resolve(root))
    assert payload["files"] == []
    assert with_project_instructions("base", root, _resolve(root)) == "base"


def test_missing_instructions_leave_prompt_unchanged(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    assert with_project_instructions("base", root, _resolve(root)) == "base"
