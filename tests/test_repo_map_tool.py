"""Integration test: the repo_map tool is reachable through the real gateway."""

from deep_harness.bootstrap import ProjectHost
from deep_harness.runtime.models import DiagnosticModel


class MapModel(DiagnosticModel):
    async def complete(self, prompt, messages, tools):
        last = messages[-1]
        if last["role"] == "tool":
            return {"role": "assistant", "content": "Map generated."}
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "map-1", "name": "repo_map", "args": {"path": "."}}],
        }


async def _send(app, session, sid, text):
    admission = await app.submit(session.id, sid, text)
    await app.wait_idle()
    return await app.store.get_admission(admission.id, session.id)


async def test_repo_map_tool_returns_ranked_symbols(tmp_path):
    (tmp_path / "core.py").write_text(
        "class Engine:\n    pass\n\ndef run_task():\n    return Engine()\n", encoding="utf-8"
    )
    (tmp_path / "user.py").write_text("from core import Engine\nx = Engine()\n", encoding="utf-8")
    model = MapModel()
    host = ProjectHost(tmp_path / "state", tmp_path, lambda scope: model)
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Map", ("repo_map",))
        assert "repo_map" in session.tools
        result = await _send(app, session, "send", "show the map")
        assert result.status == "completed"
        rows = await app.store.history(session.id, admission_id=result.id)
        tool_rows = [row for row in rows if row["role"] == "tool"]
        assert tool_rows
        import json

        payload = json.loads(tool_rows[0]["content"])
        assert "Engine" in payload["map"]
        assert payload["files_indexed"] >= 2
        assert payload["symbols_indexed"] >= 1
    finally:
        await host.close()


async def test_repo_map_is_read_only(tmp_path):
    (tmp_path / "main.py").write_text("def main(): pass\n", encoding="utf-8")
    host = ProjectHost(tmp_path / "state", tmp_path)
    try:
        app = await host.application("one")
        session = await app.create_session("create", "Map", ("repo_map",))
        before = (tmp_path / "main.py").read_text(encoding="utf-8")
        await _send(app, session, "send", "map")
        assert (tmp_path / "main.py").read_text(encoding="utf-8") == before
    finally:
        await host.close()
