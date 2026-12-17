"""Forward-only schema migration framework for business.db.

The current release is a clean-cut baseline at schema 13: existing directories
at schema <= 12 are rejected and must be recreated. This framework is kept for
future versions (v13 -> vN): every migration runs in a single transaction with
its ``PRAGMA user_version`` update and audit row, after an online backup.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from deep_harness.domain.models import DomainError

BASELINE_VERSION = 13
BASELINE_CHECKSUM = "baseline-v13"


def _normalize_sql(sql: str) -> str:
    return " ".join(str(sql).split())


def step_checksum(step: str | Callable) -> str:
    if isinstance(step, str):
        payload = "sql:" + _normalize_sql(step)
    else:
        payload = (
            "fn:"
            + getattr(step, "__module__", "")
            + "."
            + getattr(step, "__qualname__", getattr(step, "__name__", repr(step)))
        )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def migration_checksum(steps: tuple[str | Callable, ...] | list[str | Callable]) -> str:
    """Deterministic checksum over an ordered list of migration steps."""
    joined = "|".join(step_checksum(step) for step in steps)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Migration:
    to_version: int
    checksum: str
    steps: tuple[str | Callable, ...]
    from_version: int | None = None

    @classmethod
    def build(cls, to_version: int, steps) -> Migration:
        steps = tuple(steps)
        return cls(to_version=to_version, checksum=migration_checksum(steps), steps=steps)


# The clean-cut v13 baseline has no predecessor migration. Future releases add
# entries here, one Migration per new schema version, in ascending order.
MIGRATIONS: tuple[Migration, ...] = ()


def resolve_chain(from_version: int, to_version: int, migrations) -> list[Migration]:
    if from_version == to_version:
        return []
    by_version = {migration.to_version: migration for migration in migrations}
    chain: list[Migration] = []
    version = from_version
    while version < to_version:
        step = by_version.get(version + 1)
        if step is None:
            raise DomainError(
                "schema_migration_unsupported",
                f"No migration registered from schema v{version} to v{version + 1}",
            )
        chain.append(step)
        version = step.to_version
    for index, step in enumerate(chain):
        expected_from = from_version if index == 0 else chain[index - 1].to_version
        if step.from_version is not None and step.from_version != expected_from:
            raise DomainError(
                "schema_migration_unsupported",
                f"Migration to v{step.to_version} starts from the wrong version",
            )
    return chain


def _sqlite_path(engine) -> Path:
    database = engine.url.database
    if not database or database == ":memory:":
        raise DomainError("schema_backup_failed", "In-memory databases cannot be migrated")
    return Path(database)


def backup_database(engine, backup_dir: Path, *, from_version: int, to_version: int) -> Path:
    source = _sqlite_path(engine)
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = backup_dir / f"business-pre-v{from_version}-to-v{to_version}-{stamp}.db"
    try:
        size = source.stat().st_size
        free = shutil.disk_usage(backup_dir).free
        if free < size * 2:
            raise DomainError("schema_backup_failed", "Not enough disk space for migration backup")
        with sqlite3.connect(source) as original, sqlite3.connect(target) as snapshot:
            original.backup(snapshot)
            if snapshot.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise DomainError("schema_backup_failed", "Migration backup failed integrity check")
    except DomainError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise DomainError("schema_backup_failed", f"Could not back up business.db: {exc}") from exc
    return target


async def run_migrations(
    engine, chain: list[Migration], backup_dir: Path, *, from_version: int
) -> list[dict]:
    """Apply ``chain`` in order; each migration is a single transaction."""
    if not chain:
        return []
    target = chain[-1].to_version
    backup = backup_database(
        engine,
        backup_dir,
        from_version=from_version,
        to_version=target,
    )
    applied = []
    version = from_version
    for migration in chain:
        started = time.perf_counter()
        async with engine.connect() as conn:
            try:
                # pysqlite legacy transaction control does not wrap DDL in an
                # implicit transaction; start it explicitly so a failing step
                # rolls back schema changes together with the version update.
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
                for step in migration.steps:
                    if isinstance(step, str):
                        await conn.exec_driver_sql(step)
                    else:
                        await step(conn)
                await conn.exec_driver_sql(f"PRAGMA user_version={migration.to_version}")
                await conn.exec_driver_sql(
                    "INSERT OR REPLACE INTO schema_migrations"
                    "(version, checksum, applied_at, backup_path) "
                    "VALUES (?, ?, ?, ?)",
                    (migration.to_version, migration.checksum, time.time(), str(backup)),
                )
                await conn.commit()
            except DomainError:
                await conn.rollback()
                raise
            except Exception as exc:
                await conn.rollback()
                raise DomainError(
                    "schema_migration_failed",
                    f"Migration to v{migration.to_version} failed and was rolled back: {exc}",
                ) from exc
        applied.append(
            {
                "from_version": version,
                "to_version": migration.to_version,
                "checksum": migration.checksum,
                "backup": str(backup),
                "elapsed_ms": round((time.perf_counter() - started) * 1000),
            }
        )
        version = migration.to_version
    return applied
