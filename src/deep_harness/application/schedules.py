"""Durable schedule rows and idempotent service triggers for one profile."""

from __future__ import annotations

import asyncio
import logging
import time
from time import time as now_ts
from uuid import uuid4

from sqlalchemy import delete, insert, select, update

from deep_harness.application.jobs import CreateJob
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.domain.schedule import Schedule
from deep_harness.infrastructure import schema as s
from deep_harness.server_config import number

logger = logging.getLogger(__name__)


class ScheduleStore:
    def __init__(self, store):
        self.store = store

    async def list(self):
        async with self.store.engine.connect() as conn:
            rows = await conn.execute(
                select(s.schedules).order_by(s.schedules.c.created_at, s.schedules.c.id)
            )
            return [dict(row) for row in rows.mappings()]

    async def get(self, schedule_id):
        async with self.store.engine.connect() as conn:
            row = (
                (await conn.execute(select(s.schedules).where(s.schedules.c.id == schedule_id)))
                .mappings()
                .first()
            )
            return dict(row) if row else None

    async def count(self):
        async with self.store.engine.connect() as conn:
            from sqlalchemy import func

            return int(await conn.scalar(select(func.count()).select_from(s.schedules)) or 0)

    async def create(self, values):
        async with self.store.transaction() as conn:
            await conn.execute(insert(s.schedules).values(**values))

    async def update(self, schedule_id, values):
        async with self.store.transaction() as conn:
            result = await conn.execute(
                update(s.schedules).where(s.schedules.c.id == schedule_id).values(**values)
            )
            return result.rowcount == 1

    async def delete(self, schedule_id):
        async with self.store.transaction() as conn:
            result = await conn.execute(delete(s.schedules).where(s.schedules.c.id == schedule_id))
            return result.rowcount == 1

    async def due(self, now):
        async with self.store.engine.connect() as conn:
            rows = await conn.execute(
                select(s.schedules)
                .where(
                    s.schedules.c.enabled == 1,
                    s.schedules.c.next_fire.is_not(None),
                    s.schedules.c.next_fire <= now,
                )
                .order_by(s.schedules.c.next_fire)
            )
            return [dict(row) for row in rows.mappings()]


def schedule_from_row(row) -> Schedule:
    spec = row.get("spec") or {}
    return Schedule(
        session_id=row["target_id"],
        text=row["text"],
        interval_seconds=float(spec["interval_seconds"]),
        anchor_epoch=float(spec["anchor_epoch"]),
    )


class ScheduleService:
    def __init__(self, app):
        self.app = app
        self.store = ScheduleStore(app.store)
        self.lock = asyncio.Lock()
        self.task: asyncio.Task | None = None

    def _poll_seconds(self) -> float:
        return float(number("schedules.poll_seconds"))

    def _view(self, row):
        return {
            "id": row["id"],
            "target_type": row["target_type"],
            "target_id": row["target_id"],
            "text": row["text"],
            "spec": row["spec"],
            "enabled": bool(row["enabled"]),
            "last_fire": row.get("last_fire"),
            "next_fire": row.get("next_fire"),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    def _validate_spec(self, spec, text, target_type, target_id):
        if not isinstance(spec, dict):
            raise DomainError("schedule_invalid", "Schedule spec must be an object")
        interval = spec.get("interval_seconds", spec.get("interval"))
        anchor = spec.get("anchor_epoch")
        overlap = spec.get("overlap", "skip")
        catch_up = spec.get("catch_up", "skip")
        if interval is None:
            raise DomainError("schedule_invalid", "Schedule interval_seconds is required")
        if anchor is None:
            anchor = time.time()
        if overlap not in {"skip", "queue"}:
            raise DomainError("schedule_invalid", "overlap must be skip or queue")
        if catch_up not in {"skip", "once"}:
            raise DomainError("schedule_invalid", "catch_up must be skip or once")
        # Validate through the domain value object (interval >= 1, anchor > 0).
        Schedule(
            session_id=target_id,
            text=text,
            interval_seconds=float(interval),
            anchor_epoch=float(anchor),
        )
        return {
            "interval_seconds": float(interval),
            "anchor_epoch": float(anchor),
            "overlap": overlap,
            "catch_up": catch_up,
        }

    async def _validate_target(self, target_type, target_id):
        if target_type not in {"session", "job"}:
            raise DomainError("schedule_invalid", "target_type must be session or job")
        if target_type == "session":
            await self.app.store.get_session(target_id, "operator")
        else:
            await self.app.jobs.ledger.get(target_id)

    async def create(self, body):
        target_type = body.get("target_type", "session")
        target_id = str(body.get("target_id") or "")
        text = str(body.get("text") or "")
        if not target_id:
            raise DomainError("schedule_invalid", "Schedule target is required")
        if not text.strip():
            raise DomainError("schedule_invalid", "Schedule text must not be empty")
        spec = self._validate_spec(body.get("spec") or {}, text, target_type, target_id)
        await self._validate_target(target_type, target_id)
        if await self.store.count() >= int(number("schedules.max_schedules")):
            raise DomainError("schedule_limit", "Maximum number of schedules reached")
        now = now_ts()
        schedule = Schedule(target_id, text, spec["interval_seconds"], spec["anchor_epoch"])
        row = {
            "id": str(uuid4()),
            "target_type": target_type,
            "target_id": target_id,
            "text": text,
            "spec": spec,
            "enabled": 1 if body.get("enabled", True) else 0,
            "last_fire": None,
            "next_fire": schedule.next_after(now),
            "created_at": now,
            "updated_at": now,
        }
        await self.store.create(row)
        return self._view(row)

    async def get(self, schedule_id):
        row = await self.store.get(schedule_id)
        if row is None:
            raise DomainError("schedule_not_found", "Schedule does not exist")
        return self._view(row)

    async def list(self):
        return [self._view(row) for row in await self.store.list()]

    async def update(self, schedule_id, body):
        row = await self.store.get(schedule_id)
        if row is None:
            raise DomainError("schedule_not_found", "Schedule does not exist")
        values = {}
        target_type = body.get("target_type", row["target_type"])
        target_id = body.get("target_id", row["target_id"])
        text = body.get("text", row["text"])
        spec_input = body.get("spec", row["spec"])
        spec = self._validate_spec(spec_input, text, target_type, target_id)
        if target_type != row["target_type"] or target_id != row["target_id"]:
            await self._validate_target(target_type, target_id)
        values.update(
            target_type=target_type,
            target_id=target_id,
            text=text,
            spec=spec,
            updated_at=now_ts(),
        )
        if "enabled" in body:
            values["enabled"] = 1 if body["enabled"] else 0
        if "spec" in body or "text" in body or "enabled" in body:
            schedule = Schedule(target_id, text, spec["interval_seconds"], spec["anchor_epoch"])
            values["next_fire"] = schedule.next_after(now_ts())
        updated = await self.store.update(schedule_id, values)
        if not updated:
            raise DomainError("schedule_not_found", "Schedule does not exist")
        return await self.get(schedule_id)

    async def delete(self, schedule_id):
        if not await self.store.delete(schedule_id):
            raise DomainError("schedule_not_found", "Schedule does not exist")
        return {"deleted": schedule_id}

    async def tick(self, now: float | None = None):
        async with self.lock:
            current = time.time() if now is None else now
            rows = await self.store.due(current)
            results = []
            for row in rows:
                try:
                    outcome = await self._fire(row, current)
                except Exception as exc:  # health: isolate per-schedule failures
                    logger.warning(
                        "Schedule %s failed to fire: %s", row.get("id"), type(exc).__name__
                    )
                    outcome = {
                        "id": row["id"],
                        "status": "error",
                        "code": getattr(exc, "code", type(exc).__name__),
                    }
                results.append(outcome)
            return results

    async def _record_event(self, session_id, kind, payload):
        if not session_id:
            return
        try:
            async with self.app.store.transaction() as conn:
                await self.app.store.append_event(conn, session_id, kind, payload)
        except Exception:
            pass

    async def _overlapping(self, row) -> tuple[bool, str | None]:
        if row["target_type"] == "session":
            status = await self.app.store.session_status(row["target_id"], "operator")
            return bool(status.get("active_admissions")), row["target_id"]
        job = await self.app.jobs.ledger.get(row["target_id"])
        active = job.get("status") in {"running", "paused", "cancelling"} or any(
            stage.get("admission_status") in {"queued", "started", "waiting_approval", "job_paused"}
            for stage in job.get("stages", [])
        )
        session_id = next(
            (stage.get("session_id") for stage in job.get("stages", []) if stage.get("session_id")),
            None,
        )
        return active, session_id

    async def _fire(self, row, current):
        spec = row["spec"]
        schedule = schedule_from_row(row)
        fire = row.get("next_fire")
        if fire is None:
            fire = schedule.next_after(current)
        if fire > current:
            return {"id": row["id"], "status": "not_due"}
        missed = int((current - fire) // schedule.interval_seconds)
        if missed >= 1:
            if spec.get("catch_up") == "once":
                fire = fire + missed * schedule.interval_seconds
            else:
                await self._record_event(
                    row["target_id"] if row["target_type"] == "session" else None,
                    "schedule.skipped",
                    {"schedule_id": row["id"], "reason": "missed", "missed_fires": missed},
                )
                await self.store.update(
                    row["id"],
                    {
                        "next_fire": schedule.next_after(current),
                        "updated_at": now_ts(),
                    },
                )
                return {"id": row["id"], "status": "skipped", "reason": "missed"}
        overlap_enabled = spec.get("overlap", "skip") == "skip"
        if overlap_enabled:
            overlap, session_id = await self._overlapping(row)
            if overlap:
                await self._record_event(
                    session_id,
                    "schedule.skipped",
                    {"schedule_id": row["id"], "reason": "overlap", "fire": fire},
                )
                await self.store.update(
                    row["id"],
                    {
                        "next_fire": schedule.next_after(current),
                        "updated_at": now_ts(),
                    },
                )
                return {"id": row["id"], "status": "skipped", "reason": "overlap"}
        submission_key = (
            "schedule:"
            + fingerprint(
                {
                    "id": row["id"],
                    "fire": fire,
                    "target_type": row["target_type"],
                    "target_id": row["target_id"],
                    "text": row["text"],
                }
            )[:24]
        )
        if row["target_type"] == "session":
            session = await self.app.store.get_session(row["target_id"], "operator")
            await self.app.store.admit(
                session,
                principal="operator",
                submission_id=submission_key,
                text=row["text"],
                metadata={"host_generated": True, "kind": "schedule", "schedule_id": row["id"]},
            )
            self.app.schedule(session.id)
        else:
            plan = (spec or {}).get("plan")
            if plan is None:
                raise DomainError("schedule_invalid", "Job-targeted schedules require spec.plan")
            template = dict(plan)
            template["request_id"] = submission_key
            await self.app.create_job(CreateJob.model_validate(template))
        next_fire = schedule.next_after(current)
        await self.store.update(
            row["id"],
            {"last_fire": fire, "next_fire": next_fire, "updated_at": now_ts()},
        )
        return {
            "id": row["id"],
            "status": "fired",
            "fire": fire,
            "submission_key": submission_key,
        }

    async def start(self):
        if self.task is not None or self.app.closing:
            return
        self.task = asyncio.create_task(self._loop())

    async def stop(self):
        if self.task is None:
            return
        self.task.cancel()
        try:
            await self.task
        except (asyncio.CancelledError, Exception):
            pass
        self.task = None

    async def _loop(self):
        while not self.app.closing:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # health: keep the host loop alive
                logger.warning("Schedule tick failed: %s", type(exc).__name__)
            try:
                await asyncio.sleep(self._poll_seconds())
            except asyncio.CancelledError:
                raise
