"""WorkspaceIndex refresh, manifest, archive exclusion and bounded retrieval."""

import sqlite3
import zipfile
from pathlib import Path

import pytest

from deep_harness.application.config import WorkspaceIndexSettings
from deep_harness.application.context_pack import ContextPackArgs, context_pack
from deep_harness.application.symbols import SymbolArgs, symbols
from deep_harness.application.workspace import SearchFilesArgs, search_files
from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError
from deep_harness.infrastructure.workspace_index import WorkspaceIndex


def _paths(root: Path):
    def path(name):
        target = (root / name).resolve()
        return target

    return path


def test_workspace_index_incremental_refresh_and_skips(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text(
        "def run():\n    return 1\n\nrun()\n", encoding="utf-8"
    )
    (root / "src" / "helper.py").write_text("def help_me():\n    pass\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "secret.py").write_text("def ignored(): pass\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "dep.py").write_text("def dep(): pass\n", encoding="utf-8")
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    index = WorkspaceIndex(root, tmp_path / "index")

    assert index.status()["state"] == "unavailable"
    status = index.refresh()
    assert status["state"] == "fresh"
    assert status["file_count"] == 2
    assert "src/main.py" in (index.lookup_symbols(["run"]) or [])[0]["path"]
    assert not any(
        row["path"] in {".env", ".git/secret.py", "node_modules/dep.py"}
        for row in index.lookup_symbols(["ignored", "dep", "SECRET"])
        or []
    )
    first_digest = index.manifest_digest()

    (root / "src" / "main.py").write_text(
        "def run():\n    return 2\n\nclass Runner:\n    pass\n", encoding="utf-8"
    )
    (root / "src" / "helper.py").unlink()
    (root / "docs.py").write_text("def docs():\n    pass\n", encoding="utf-8")
    status = index.refresh(force=True)
    assert status["state"] == "fresh"
    assert status["file_count"] == 2
    assert index.lookup_symbols(["help_me"]) == []
    assert index.lookup_symbols(["Runner"])
    assert index.lookup_symbols(["docs"])
    assert index.manifest_digest() != first_digest

    # Storage keeps metadata, not source text.
    connection = sqlite3.connect(index.path)
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(files)")}
        assert not {"content", "text", "source"}.intersection(columns)
    finally:
        connection.close()


def test_corrupt_index_is_rebuilt_on_refresh(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    index = WorkspaceIndex(root, tmp_path / "index")
    index.refresh()
    index.path.write_bytes(b"not a sqlite database")
    # Opening the corrupt file degrades instead of raising.
    assert index.status()["state"] in {"unavailable", "fresh"}
    rebuilt = index.refresh(force=True)
    assert rebuilt["state"] == "fresh"
    assert index.lookup_symbols(["value"])


def test_index_settings_can_disable_index(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    index = WorkspaceIndex(
        root, tmp_path / "index", settings=WorkspaceIndexSettings(enabled=False)
    )
    assert index.status()["state"] == "unavailable"
    assert index.refresh()["state"] == "unavailable"


def test_search_files_v2_cursor_and_rejects_v1_token(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for ordinal in range(6):
        (root / f"file{ordinal}.txt").write_text(
            f"needle line {ordinal}\n", encoding="utf-8"
        )
    path = _paths(root)
    first = search_files(
        SearchFilesArgs(path=".", query="needle", max_results=2), path, path
    )
    assert len(first["matches"]) == 2
    assert first["backend"] in {"rg", "python"}
    assert first["next_cursor"]
    second = search_files(
        SearchFilesArgs(
            path=".", query="needle", max_results=2, cursor=first["next_cursor"]
        ),
        path,
        path,
    )
    assert len(second["matches"]) == 2
    assert {row["path"] for row in first["matches"]}.isdisjoint(
        {row["path"] for row in second["matches"]}
    )
    with pytest.raises(DomainError) as error:
        search_files(
            SearchFilesArgs(path=".", query="needle", cursor="djE6YmFk"), path, path
        )
    assert error.value.code == "search_cursor_invalid"
    with pytest.raises(DomainError) as error:
        search_files(SearchFilesArgs(path="../outside", query="needle"), path, path)
    assert error.value.code in {
        "path_outside_workspace",
        "invalid_path",
        "path_denied",
        "not_directory",
    }


def test_symbols_and_context_pack_use_index(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "calc.py").write_text(
        "def add(left, right):\n    return left + right\n\nanswer = add(1, 2)\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("# Calculator\nadd two numbers\n", encoding="utf-8")
    path = _paths(root)
    index = WorkspaceIndex(root, tmp_path / "index")
    index.refresh()

    result = symbols(SymbolArgs(query="add", max_results=1), path, path, index=index)
    assert result["backend"] == "index"
    assert result["matches"][0]["path"] == "src/calc.py"
    assert result["matches"][0]["kind"] == "definition"

    pack = context_pack(
        ContextPackArgs(question="add calculator", max_tokens=2000),
        path,
        path,
        index=index,
    )
    assert pack["sections"]
    assert pack["sections"][0]["path"] in {"src/calc.py", "README.md"}
    assert pack["sections"][0]["sha256"]
    assert pack["symbols"]
    assert pack["estimated"] is True
    assert pack["backend"].startswith("index")


async def test_profile_archive_excludes_workspace_index(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    host = ProjectHost(tmp_path / "state", root)
    try:
        app = await host.application("profile")
        index = WorkspaceIndex(root, app.scope.state_root / "index")
        assert index.refresh()["state"] == "fresh"
        assert (app.scope.state_root / "index").is_dir()
        archive = tmp_path / "profile.zip"
        await app.backup(archive)
        with zipfile.ZipFile(archive) as bundle:
            names = bundle.namelist()
        assert not any(name == "index" or name.startswith("index/") for name in names)
    finally:
        await host.close()
