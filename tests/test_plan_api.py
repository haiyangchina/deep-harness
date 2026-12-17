"""Plan mode is exposed as a read-only, reviewable HTTP contract."""

import httpx
import pytest

from deep_harness.bootstrap import ProjectHost
from deep_harness.runtime.models import DiagnosticModel
from deep_harness.transports.api import create_api

TOKEN = "test-local-operator-token-with-32-characters"


@pytest.mark.asyncio
async def test_plan_endpoint_renders_reviewable_plan(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path, lambda _: DiagnosticModel())
    api = create_api(host, TOKEN, workspace_id="one")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api), base_url="http://local",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client:
            response = await client.post(
                "/profiles/one/plans",
                json={
                    "title": "Add caching",
                    "objective": "Reduce repeated reads",
                    "steps": [
                        {"action": "Inspect cache module", "paths": ["src/cache.py"],
                         "rationale": "Understand current API"}
                    ],
                    "risks": ["Cache invalidation"],
                    "verification": ["Run test suite"],
                    "evidence": ["src/cache.py:12"],
                },
            )
            assert response.status_code == 200
            body = response.json()
            assert body["digest"]
            assert "# Add caching" in body["plan"]
            assert "src/cache.py" in body["plan"]
            assert "Plan digest:" in body["plan"]

            tools = await client.get("/profiles/one/plan/tools")
            assert tools.status_code == 200
            assert "search_files" in tools.json()["tools"]

            # Plan mode never grants mutating tools.
            assert "write" not in tools.json()["tools"]
            assert not (tmp_path / "cache.py").exists()
    finally:
        await host.close()
