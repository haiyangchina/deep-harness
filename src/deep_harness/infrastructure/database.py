"""Initialize or validate the current business database under the Profile owner lock."""

import time
from pathlib import Path

from deep_harness.domain.models import DomainError
from deep_harness.infrastructure import schema as s
from deep_harness.infrastructure.migrations import (
    BASELINE_CHECKSUM,
    BASELINE_VERSION,
    MIGRATIONS,
    resolve_chain,
    run_migrations,
)

SCHEMA_VERSION = 13
HOT_INDEXES = (
    "events(session_id, seq)",
    "model_receipts(admission_id)",
    "model_receipts(admission_id, kind)",
    "effects(admission_id)",
    "admissions(session_id, status, ordinal)",
    "messages(admission_id, ordinal)",
    "messages(session_id, ordinal)",
    "interactions(admission_id, decision)",
    "context_compactions(session_id, revision)",
    "task_step_attempts(admission_id)",
    "task_step_attempts(task_id, failure_fingerprint)",
    "job_stage_attempts(job_id, position, attempt)",
    "schedules(enabled, next_fire)",
    "admissions(session_id, principal, submission_id)",
    "jobs(request_id)",
    "sessions(profile_id, principal, request_id)",
    "context_heads(session_id)",
)


async def validate_tables(conn, tables, required):
    if not required.issubset(tables):
        raise DomainError("schema_unrecognized", "Database is not a supported deep-harness schema")
    for name in sorted(required):
        columns = {row[1] for row in await conn.exec_driver_sql(f"PRAGMA table_info({name})")}
        expected = set(s.metadata.tables[name].columns.keys())
        if not expected.issubset(columns):
            raise DomainError("schema_unrecognized", f"Database table {name} is incomplete")


async def create_schema(conn):
    await conn.run_sync(s.metadata.create_all)
    await conn.exec_driver_sql(
        "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts "
        "USING fts5(session_id UNINDEXED, message_id UNINDEXED, content)"
    )
    await conn.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages "
        "BEGIN INSERT INTO messages_fts(rowid, session_id, message_id, content) "
        "VALUES (new.ordinal, new.session_id, new.id, "
        "json_extract(new.payload, '$.content')); END"
    )
    await conn.exec_driver_sql(
        "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts "
        "USING fts5(profile_id UNINDEXED, memory_id UNINDEXED, content)"
    )
    await conn.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS memories_fts_insert AFTER INSERT ON memories "
        "BEGIN INSERT INTO memories_fts(rowid, profile_id, memory_id, content) "
        "VALUES (new.rowid, new.profile_id, new.id, new.content); END"
    )
    for target in HOT_INDEXES:
        name = target.replace("(", "_").replace(", ", "_").removesuffix(")")
        await conn.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS ix_harness_{name} ON {target}"
        )
    await conn.exec_driver_sql(
        "INSERT OR REPLACE INTO schema_migrations(version, checksum, applied_at, backup_path) "
        "VALUES (?, ?, ?, NULL)",
        (BASELINE_VERSION, BASELINE_CHECKSUM, time.time()),
    )
    await conn.exec_driver_sql(f"PRAGMA user_version={SCHEMA_VERSION}")


async def initialize_database(engine, *, migrations=None, backup_dir: Path | None = None):
    """Create a fresh v13 schema, validate a current one, or migrate forward.

    Clean cut: any existing directory at schema 1..12 (including v12) is
    rejected without modifying a single byte. The migration framework is used
    only from v13 onward; the current registry is empty.
    """
    migrations = MIGRATIONS if migrations is None else migrations
    async with engine.connect() as conn:
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        await conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            version = (await conn.exec_driver_sql("PRAGMA user_version")).scalar_one()
            if version > SCHEMA_VERSION:
                raise DomainError(
                    "schema_too_new", "Database requires a newer deep-harness version"
                )
            tables = set(
                (
                    await conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT LIKE 'sqlite_%'"
                    )
                ).scalars()
            )
            if version == SCHEMA_VERSION:
                await validate_tables(conn, tables, set(s.metadata.tables))
                if not {"messages_fts", "memories_fts"}.issubset(tables):
                    raise DomainError("schema_unrecognized", "Search indexes are missing")
                await conn.commit()
                return
            if version != 0:
                # v1..v12 (including the previous v12 baseline): clean cut.
                raise DomainError(
                    "schema_unsupported",
                    "Clean-cut release requires a new state directory (schema v13).",
                )
            if tables:
                raise DomainError(
                    "schema_unsupported", "Use a new state directory for this release"
                )
            await create_schema(conn)
            await conn.commit()
            return
        except BaseException:
            await conn.rollback()
            raise


async def migrate_from_current(engine, *, migrations, target_version: int, backup_dir: Path):
    """Apply registered forward migrations from the directory's current version."""
    async with engine.connect() as conn:
        version = (await conn.exec_driver_sql("PRAGMA user_version")).scalar_one()
    chain = resolve_chain(version, target_version, migrations)
    return await run_migrations(engine, chain, backup_dir, from_version=version)
