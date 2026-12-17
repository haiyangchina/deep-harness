"""Persistence helpers for Task Ledger rows."""

from __future__ import annotations

from sqlalchemy import delete, insert, select, update

from deep_harness.infrastructure import schema as s


class TaskLedgerStore:
    def __init__(self, store):
        self.store = store

    async def get(self, task_id):
        async with self.store.engine.connect() as conn:
            row = (
                (await conn.execute(select(s.task_states).where(s.task_states.c.id == task_id)))
                .mappings()
                .first()
            )
            return dict(row) if row else None

    async def by_session(self, session_id):
        async with self.store.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(s.task_states).where(s.task_states.c.session_id == session_id)
                    )
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    async def by_job(self, job_id):
        async with self.store.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(s.task_states).where(s.task_states.c.job_id == job_id)
                    )
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    async def attempts(self, task_id):
        async with self.store.engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        select(s.task_step_attempts)
                        .where(s.task_step_attempts.c.task_id == task_id)
                        .order_by(
                            s.task_step_attempts.c.step_id,
                            s.task_step_attempts.c.attempt,
                        )
                    )
                )
                .mappings()
                .all()
            )
            return [dict(row) for row in rows]

    async def insert_state(self, conn, values):
        await conn.execute(insert(s.task_states).values(**values))
        return values["id"]

    async def update_state(self, conn, task_id, expected_revision, values):
        result = await conn.execute(
            update(s.task_states)
            .where(
                s.task_states.c.id == task_id,
                s.task_states.c.revision == expected_revision,
            )
            .values(**values)
        )
        return result.rowcount

    async def upsert_attempt(self, conn, values):
        statement = insert(s.task_step_attempts)
        if conn.dialect.name == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            statement = sqlite_insert(s.task_step_attempts).values(**values)
            statement = statement.on_conflict_do_update(
                index_elements=["task_id", "step_id", "attempt"],
                set_={
                    key: values[key]
                    for key in ("admission_id", "session_id", "status", "reason",
                                "failure_fingerprint", "evidence", "ended_at")
                    if key in values
                },
            )
        await conn.execute(statement)

    async def next_attempt(self, task_id, step_id, conn=None):
        if conn is None:
            async with self.store.engine.connect() as local:
                return await self.next_attempt(task_id, step_id, local)
        from sqlalchemy import func

        value = await conn.scalar(
            select(func.max(s.task_step_attempts.c.attempt)).where(
                s.task_step_attempts.c.task_id == task_id,
                s.task_step_attempts.c.step_id == step_id,
            )
        )
        return int(value or 0) + 1

    async def delete_for_job(self, conn, job_id):
        await conn.execute(delete(s.task_states).where(s.task_states.c.job_id == job_id))
