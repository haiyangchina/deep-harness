"""Schema 13 baseline, clean-cut rejection and forward migration framework."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from deep_harness.domain.models import DomainError
from deep_harness.infrastructure import schema as s
from deep_harness.infrastructure.database import (
    SCHEMA_VERSION,
    initialize_database,
    migrate_from_current,
)
from deep_harness.infrastructure.migrations import BASELINE_VERSION, Migration
from deep_harness.infrastructure.store import BusinessStore


def _engine(path: Path):
    return create_async_engine(f"sqlite+aiosqlite:///{path}")


async def test_fresh_database_creates_v13_baseline_with_new_tables(tmp_path):
    store = BusinessStore(tmp_path, "profile")
    try:
        await store.open()
        with closing(sqlite3.connect(tmp_path / "business.db")) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert {
                "context_heads",
                "context_archives",
                "context_compactions",
                "task_states",
                "task_step_attempts",
                "schedules",
            }.issubset(tables)
            row = conn.execute(
                "SELECT version, checksum FROM schema_migrations"
            ).fetchone()
            assert row == (BASELINE_VERSION, "baseline-v13")
    finally:
        await store.close()


@pytest.mark.parametrize("version", [1, 12])
async def test_old_schema_directories_are_rejected_without_modifying_bytes(tmp_path, version):
    path = tmp_path / "business.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE legacy(value TEXT)")
        conn.execute("INSERT INTO legacy VALUES ('keep')")
        conn.execute(f"PRAGMA user_version={version}")
        conn.commit()
    content = path.read_bytes()
    store = BusinessStore(tmp_path, "profile")
    try:
        with pytest.raises(DomainError) as error:
            await store.open()
        assert error.value.code == "schema_unsupported"
    finally:
        await store.close()
    assert path.read_bytes() == content


async def test_future_schema_version_is_rejected(tmp_path):
    path = tmp_path / "business.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA user_version=99")
    engine = _engine(path)
    try:
        with pytest.raises(DomainError) as error:
            await initialize_database(engine)
        assert error.value.code == "schema_too_new"
    finally:
        await engine.dispose()


async def test_forward_migration_from_v13_creates_audit_and_backup(tmp_path):
    path = tmp_path / "business.db"
    engine = _engine(path)
    try:
        await initialize_database(engine)
        migration = Migration.build(
            14,
            [
                "CREATE TABLE extra (id INTEGER PRIMARY KEY, value TEXT)",
                "CREATE INDEX ix_extra_value ON extra(value)",
            ],
        )
        backup_dir = tmp_path / "backups"
        applied = await migrate_from_current(
            engine, migrations=(migration,), target_version=14, backup_dir=backup_dir
        )
        assert applied[0]["from_version"] == BASELINE_VERSION
        assert applied[0]["to_version"] == 14
        assert await asyncio.to_thread(Path(applied[0]["backup"]).is_file)
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 14
            row = conn.execute(
                "SELECT version, checksum, backup_path FROM schema_migrations WHERE version=14"
            ).fetchone()
            assert row[0] == 14
            assert row[1] == migration.checksum
            assert row[2] == applied[0]["backup"]
            conn.execute("INSERT INTO extra(value) VALUES ('ok')")
    finally:
        await engine.dispose()


async def test_failed_forward_migration_rolls_back_single_step(tmp_path):
    path = tmp_path / "business.db"
    engine = _engine(path)
    try:
        await initialize_database(engine)
        migration = Migration.build(
            14,
            [
                "CREATE TABLE partial (id INTEGER)",
                "THIS IS NOT VALID SQL",
            ],
        )
        backup_dir = tmp_path / "backups"
        with pytest.raises(DomainError) as error:
            await migrate_from_current(
                engine, migrations=(migration,), target_version=14, backup_dir=backup_dir
            )
        assert error.value.code == "schema_migration_failed"
        assert list(backup_dir.glob("*.db"))
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == BASELINE_VERSION
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert "partial" not in tables
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM schema_migrations WHERE version=14"
                ).fetchone()[0]
                == 0
            )
    finally:
        await engine.dispose()


async def test_missing_forward_step_is_reported(tmp_path):
    path = tmp_path / "business.db"
    engine = _engine(path)
    try:
        await initialize_database(engine)
        with pytest.raises(DomainError) as error:
            await migrate_from_current(
                engine, migrations=(), target_version=14, backup_dir=tmp_path / "backups"
            )
        assert error.value.code == "schema_migration_unsupported"
    finally:
        await engine.dispose()


def test_schema_has_expected_new_tables_defined():
    assert SCHEMA_VERSION == 13
    names = (
        "context_heads",
        "context_archives",
        "context_compactions",
        "task_states",
        "schedules",
    )
    for name in names:
        assert name in s.metadata.tables
