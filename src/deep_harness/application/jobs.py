"""Checkpointed coordination of explicitly planned long tasks."""

import asyncio
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from deep_harness.application.capabilities import CORE_TOOLS, READ_ONLY_CORE
from deep_harness.application.coding_evidence import coding_evidence
from deep_harness.application.config import (
    ExecutionSettings,
    load_continuation_settings,
)
from deep_harness.application.tasks import TaskService
from deep_harness.application.workspace import PROJECT_PROMPT
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.domain.shell_contract import TERMINAL_TOOL
from deep_harness.infrastructure.jobs import JobLedger
from deep_harness.server_config import number


class ConfiguredStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["agent", "verify", "tool"]
    model_id: str
    tools: tuple[str, ...] = ()
    source: int | None = Field(default=None, ge=0)
    schema_: dict | None = Field(default=None, alias="schema")
    instructions: str = ""


class StagePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=number("stage.title_max_length"))
    goal: str = Field(min_length=1, max_length=number("stage.goal_max_length"))
    acceptance: str = Field(min_length=1, max_length=number("stage.acceptance_max_length"))
    group: int | None = Field(default=None, ge=0)
    read_only: bool = False
    verify: bool = False
    verification_command: str | None = Field(
        default=None, min_length=1, max_length=number("shell.command_max_length")
    )
    depends_on: list[int] = Field(default_factory=list, max_length=number("jobs.stages_max_length"))
    step: ConfiguredStep | None = None


class JobBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    wall_seconds: int = Field(
        default=number("job_budget.wall_seconds"), ge=1, le=number("job_budget.wall_seconds_max")
    )
    max_model_calls: int = Field(
        default=number("job_budget.max_model_calls"),
        ge=1,
        le=number("job_budget.max_model_calls_max"),
    )
    max_tool_calls: int = Field(
        default=number("job_budget.max_tool_calls"),
        ge=1,
        le=number("job_budget.max_tool_calls_max"),
    )
    max_run_tokens: int = Field(
        default=number("job_budget.max_run_tokens"),
        ge=number("job_budget.max_run_tokens_min"),
        le=number("job_budget.max_run_tokens_max"),
    )


class CreateJob(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=number("jobs.request_id_max_length"))
    goal: str = Field(min_length=1, max_length=number("jobs.goal_max_length"))
    engine: Literal["standard", "deep"] = "standard"
    stages: list[StagePlan] = Field(min_length=1, max_length=number("jobs.stages_max_length"))
    budget: JobBudget = Field(default_factory=JobBudget)
    parallelism: int = Field(
        default=number("jobs.parallelism"), ge=1, le=number("jobs.parallelism_max")
    )
    deadline_seconds: int | None = Field(default=None, ge=1, le=number("jobs.deadline_seconds_max"))

    @model_validator(mode="after")
    def validate_plan(self):
        previous = -1
        counts = {}
        for stage in self.stages:
            group = previous + 1 if stage.group is None else stage.group
            if group < previous:
                raise ValueError("Stage groups must be in ascending order")
            previous = stage.group = group
            counts[group] = counts.get(group, 0) + 1
            if stage.verification_command is not None and not stage.verify:
                raise ValueError("A verification command requires command verification")
            if stage.read_only and stage.verify:
                raise ValueError("A command-verification stage cannot be read-only")
        if any(counts[stage.group] > 1 and not stage.read_only for stage in self.stages):
            raise ValueError("Stages in a shared group must be read-only")
        count = len(self.stages)
        for position, stage in enumerate(self.stages):
            deps = list(stage.depends_on or [])
            if len(set(deps)) != len(deps):
                raise ValueError("duplicate depends_on entries")
            if any(dep == position or dep < 0 or dep >= count for dep in deps):
                raise ValueError("depends_on must reference another stage position")
            # acyclic check by topological sort
            pending = {index: set(self.stages[index].depends_on or []) for index in range(count)}
            while pending:
                ready = [index for index, deps in pending.items() if not deps]
                if not ready:
                    raise ValueError("depends_on graph must be acyclic")
                for index in ready:
                    pending.pop(index)
                for deps in pending.values():
                    deps.difference_update(ready)
        limits = self.budget.model_dump()
        # max_run_tokens == 0 means unlimited, so it imposes no per-stage floor.
        bounded = {key: value for key, value in limits.items() if value > 0}
        if any(value < count for value in bounded.values()):
            raise ValueError("Budget is too small to assign to every stage")
        if limits["max_run_tokens"] > 0 and limits["max_run_tokens"] < count * max(
            1, number("execution.max_run_tokens_min")
        ):
            raise ValueError("Budget is too small to assign to every stage")
        return self


class StageResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["complete", "incomplete"]
    summary: str = Field(min_length=1, max_length=number("stage_report.summary_max_length"))
    artifacts: list[str] = Field(max_length=number("stage_report.artifacts_max_length"))
    next_step: str | None = Field(
        default=None, max_length=number("stage_report.next_step_max_length")
    )


def result_for(stage):
    if stage["accepted_evidence"] is not None:
        return {
            "status": "complete",
            "summary": stage["accepted_evidence"],
            "artifacts": [],
            "next_step": "",
        }
    if stage["admission_status"] != "completed":
        return None
    raw = stage["result"]
    if not isinstance(raw, str) or len(raw) > number("stage_report.max_chars"):
        return None
    value = raw.strip()
    if value.startswith("```json") and value.endswith("```"):
        value = value[7:-3].strip()
    try:
        return StageResult.model_validate_json(value).model_dump()
    except ValidationError:
        return None


class JobService:
    def __init__(self, app):
        self.app = app
        self.ledger = JobLedger(app.store)
        self.lock = asyncio.Lock()
        self.model_lock = asyncio.Lock()

    def runtime_hash(self):
        return fingerprint(self.app.sessions.snapshot(CORE_TOOLS))

    async def create(self, plan):
        async with self.lock:
            definition = plan.model_dump()
            for stage in definition["stages"]:
                if stage["verification_command"] is None:
                    stage.pop("verification_command")
                if stage["step"] is None:
                    stage.pop("step")
                else:
                    stage["step"]["schema"] = stage["step"].pop("schema_")
            job_id = await self.ledger.create(
                plan.request_id,
                definition,
                await self.planned_runtime(definition["stages"]),
                time.time() + plan.deadline_seconds if plan.deadline_seconds is not None else None,
            )
            await self._tasks().create_for_job(
                {"id": job_id, "goal": plan.goal}, definition["stages"]
            )
        self.kick(job_id)
        return await self.detail(job_id)

    def _tasks(self):
        return TaskService(self.app.store, self.app.executions)

    def _continuation_settings(self):
        return load_continuation_settings()

    async def _used_totals(self, job):
        used = {"wall_seconds": 0.0, "max_model_calls": 0, "max_tool_calls": 0, "max_run_tokens": 0}
        seen = set()
        for attempt in job.get("attempts") or []:
            admission_id = attempt.get("admission_id")
            if not admission_id or admission_id in seen:
                continue
            seen.add(admission_id)
            entry = await self.ledger.evidence(admission_id)
            used["wall_seconds"] += float(attempt.get("active_seconds") or 0.0)
            used["max_model_calls"] += int(entry.get("model_calls") or 0)
            used["max_tool_calls"] += int(entry.get("tool_calls") or 0)
            used["max_run_tokens"] += int(entry.get("tokens") or 0)
        return used

    async def attempt_limits(self, job, position):
        settings = self._continuation_settings()
        count = len(job["stages"])
        used = await self._used_totals(job)
        remaining = {
            key: (
                0 if key == "max_run_tokens" and value == 0
                else max(0, value - used.get(key, 0))
            )
            for key, value in job["budget"].items()
        }
        limits = self.app.limits.model_dump()
        for key, value in job["budget"].items():
            if key == "max_run_tokens" and value == 0:
                # Job budget unlimited: inherit the host limit (0 = unlimited,
                # positive = host fuse) instead of dividing zero.
                continue
            share = value // count + int(position < value % count)
            cap = limits.get(key, share)
            if key == "max_run_tokens" and cap == 0:
                cap = share
            limits[key] = min(cap, share, remaining[key])
        minima = {
            "max_model_calls": settings.min_attempt_model_calls,
            "max_tool_calls": max(0, settings.min_attempt_tool_calls),
            "max_run_tokens": settings.min_attempt_run_tokens,
            "wall_seconds": 1,
        }
        if any(
            limits.get(key, 0) < minima[key]
            for key in minima
            if not (key == "max_run_tokens" and limits.get(key) == 0)
        ):
            raise DomainError(
                "job_budget_exhausted",
                "Remaining job budget is too small to start another attempt",
            )
        return ExecutionSettings.model_validate(limits).model_dump()

    async def planned_runtime(self, stages):
        if not any(stage.get("step") for stage in stages):
            return self.runtime_hash()
        if self.app.models is None or any(not stage.get("step") for stage in stages):
            raise DomainError("workflow_config", "Configured steps require a server workflow")
        snapshots = []
        for stage in stages:
            step = stage["step"]
            tools = tuple(step["tools"])
            snapshots.append(
                self.app.sessions.snapshot(
                    tools,
                    mcp_catalog=await self.app.sessions.catalog_for(tools),
                    model_id=step["model_id"],
                )
            )
        return fingerprint(snapshots)

    def kick(self, job_id, *, wake_existing=False):
        if not self.app.closing:
            self.app.track(asyncio.create_task(self.advance(job_id, wake_existing=wake_existing)))

    async def after_session(self, session_id):
        owner = await self.ledger.owner(session_id)
        if owner is not None:
            self.kick(owner["job_id"])

    async def verified(self, stage):
        report = result_for(stage)
        return self.accepted(stage, report, await self.verification(stage) if report else None)

    @staticmethod
    def accepted(stage, report, evidence):
        if not report or report["status"] != "complete":
            return False
        if stage["accepted_evidence"] is not None or not stage["definition"]["verify"]:
            return True
        return (
            evidence is not None
            and type(evidence["exit_code"]) is int
            and evidence["exit_code"] == 0
        )

    async def verification(self, stage):
        if not stage["admission_id"] or not stage["definition"]["verify"]:
            return None
        messages = await self.app.store.history(
            stage["session_id"], admission_id=stage["admission_id"]
        )
        files, commands, last_write = coding_evidence(messages)
        expected = stage["definition"].get("verification_command")
        # The most recent command must be the verifier. Other shell operations
        # can also mutate the workspace even when they supplied no file receipt.
        if not commands:
            return None
        last = commands[-1]
        if last["batch"] <= last_write:
            return None
        if expected is not None and (
            last["tool"] != TERMINAL_TOOL or last["arguments"].get("command") != expected
        ):
            return None
        if last["arguments"].get("purpose") == "reproduce":
            return None
        if sum(command["batch"] == last["batch"] for command in commands) > 1:
            return None
        return {**last, "files": files}

    async def detail(self, job_id):
        job = await self.ledger.get(job_id)
        used = {"wall_seconds": 0.0, "max_model_calls": 0, "max_tool_calls": 0, "max_run_tokens": 0}
        richer_attempts = []
        seen = set()
        for attempt in job.get("attempts") or []:
            entry = None
            if attempt.get("admission_id"):
                key = attempt["admission_id"]
                if key not in seen:
                    seen.add(key)
                    entry = await self.ledger.evidence(key)
                    used["wall_seconds"] += float(attempt.get("active_seconds") or 0.0)
                    used["max_model_calls"] += int(entry["model_calls"])
                    used["max_tool_calls"] += int(entry["tool_calls"])
                    used["max_run_tokens"] += int(entry["tokens"])
            richer_attempts.append(
                {
                    **attempt,
                    "used": {
                        "wall_seconds": float(attempt.get("active_seconds") or 0.0),
                        "max_model_calls": int((entry or {}).get("model_calls") or 0),
                        "max_tool_calls": int((entry or {}).get("tool_calls") or 0),
                        "max_run_tokens": int((entry or {}).get("tokens") or 0),
                    },
                    "evidence": entry,
                }
            )
        job["attempts"] = richer_attempts
        for stage in job["stages"]:
            stage["report"] = result_for(stage)
            stage["verification"] = await self.verification(stage)
            stage["verified"] = self.accepted(stage, stage["report"], stage["verification"])
            stage["evidence"] = None
            if stage["admission_id"]:
                entry = await self.ledger.evidence(stage["admission_id"])
                stage["evidence"] = entry
        job["used"] = used
        job["remaining"] = {
            key: (
                0 if key == "max_run_tokens" and value == 0 else max(0, value - used[key])
            )
            for key, value in job["budget"].items()
        }
        task = await self._tasks().get_for_job(job_id)
        job["task"] = task
        handoff = None
        handoff_attempt = next(
            (a for a in reversed(richer_attempts) if a.get("continuation_reason")), None
        )
        if task is not None and handoff_attempt is not None:
            package = await self._tasks().build_continuation(
                task["id"],
                reason=handoff_attempt["continuation_reason"],
                next_attempt=handoff_attempt.get("attempt"),
                permission_mode="ask",
            )
            handoff = {
                "reason": handoff_attempt["continuation_reason"],
                "next_step": package.next_step,
                "facts_digest": package.facts_digest,
                "task_id": task["id"],
            }
        job["handoff"] = handoff
        return job

    async def command(
        self, job_id, action, *, position=None, evidence=None, force=False, reason=None
    ):
        if action == "retry_stage":
            return await self.retry_stage(job_id, position, force=force, reason=reason)
        async with self.lock:
            job = await self.ledger.get(job_id)
            if job["status"] in {"completed", "cancelled", "cancelling"}:
                return await self.detail(job_id)
            if action == "pause":
                await self.ledger.set_status(
                    job_id, "paused", "Active stages pause at the next safe execution boundary"
                )
            elif action == "cancel":
                await self.ledger.set_status(job_id, "cancelling", "Waiting for active stages")
            elif action == "accept":
                if (
                    job["status"] != "blocked"
                    or position is None
                    or not evidence
                    or not evidence.strip()
                ):
                    raise DomainError(
                        "job_not_reviewable", "A blocked stage needs concrete evidence"
                    )
                stage = next((item for item in job["stages"] if item["position"] == position), None)
                if not stage or stage["admission_status"] not in {
                    "reconciled",
                    "interrupted",
                    "completed",
                }:
                    raise DomainError("job_not_reviewable", "Reconcile unknown effects first")
                if await self.verified(stage) or any(
                    effect["status"] == "dispatched"
                    for effect in (await self.ledger.evidence(stage["admission_id"]))["effects"]
                ):
                    raise DomainError(
                        "job_not_reviewable", "Stage already verified or needs reconciliation"
                    )
                await self.ledger.accept(job_id, position, evidence.strip())
            elif action == "resume":
                if job["deadline"] is not None and job["deadline"] <= time.time():
                    raise DomainError("job_deadline", "The long-task deadline has elapsed")
                unsafe = any(
                    stage["admission_status"]
                    in {"unknown", "interrupted", "reconciled", "cancelled"}
                    and stage["accepted_evidence"] is None
                    for stage in job["stages"]
                )
                if unsafe:
                    raise DomainError("job_blocked", "Review the stopped stage before continuing")
                await self.ledger.set_status(job_id, "running")
        self.kick(job_id, wake_existing=action == "resume")
        return await self.detail(job_id)

    async def _sync_attempts(self, job):
        changed = False
        for attempt in job.get("attempts") or []:
            if attempt.get("attempt") is None or attempt.get("status") != "attached":
                continue
            status = attempt.get("admission_status")
            target = None
            if status == "completed":
                target = "completed"
            elif status in {"unknown", "reconciled"}:
                target = "failed"
            elif status == "cancelled":
                target = "cancelled"
            elif status == "interrupted":
                target = "interrupted"
            if target is not None:
                await self.ledger.update_attempt(
                    job["id"],
                    attempt["position"],
                    attempt["attempt"],
                    status=target,
                    ended_at=time.time(),
                )
                changed = True
        return changed

    async def _can_continue(self, job, stage):
        settings = self._continuation_settings()
        attempts = await self.ledger.attempts(job["id"], stage["position"])
        latest = stage.get("attempt") or 0
        if not settings.enabled:
            return False, "Continuation is disabled"
        if latest >= settings.max_attempts_per_stage:
            return False, (
                f"Stage {stage['position'] + 1} reached max_attempts_per_stage "
                f"({settings.max_attempts_per_stage}); use retry_stage with a reason"
            )
        fingerprint_value = stage.get("failure_fingerprint")
        if fingerprint_value:
            same = sum(1 for row in attempts if row.get("failure_fingerprint") == fingerprint_value)
            if same >= settings.max_same_failure:
                return False, (
                    f"Stage {stage['position'] + 1} repeated the same failure fingerprint; "
                    "use retry_stage with force and a reason after changing evidence"
                )
        return True, ""

    async def retry_stage(self, job_id, position, *, force=False, reason=None):
        if position is None:
            raise DomainError("job_not_reviewable", "retry_stage requires a stage position")
        async with self.lock:
            job = await self.ledger.get(job_id)
            if job["status"] in {"completed", "cancelled", "cancelling"}:
                raise DomainError("job_not_reviewable", "Job is not retryable")
            if force and not str(reason or "").strip():
                raise DomainError("job_not_reviewable", "force retry requires a reason")
            stage = next((item for item in job["stages"] if item["position"] == position), None)
            if stage is None:
                raise DomainError("job_not_reviewable", "Unknown stage position")
            if await self.verified(stage):
                raise DomainError("job_not_reviewable", "Stage is already verified")
            if stage.get("admission_id"):
                entry = await self.ledger.evidence(stage["admission_id"])
                if any(effect["status"] == "dispatched" for effect in entry["effects"]):
                    raise DomainError(
                        "job_not_reviewable",
                        "Pending dispatched effects must be reconciled before retrying",
                    )
            settings = self._continuation_settings()
            attempts = await self.ledger.attempts(job_id, position)
            if not force:
                if len(attempts) >= settings.max_attempts_per_stage:
                    raise DomainError(
                        "job_retry_denied",
                        "Stage reached max_attempts_per_stage; retry with force and a reason",
                    )
                fp = stage.get("failure_fingerprint")
                if fp:
                    same = sum(1 for row in attempts if row.get("failure_fingerprint") == fp)
                    if same >= settings.max_same_failure:
                        raise DomainError(
                            "job_retry_denied",
                            "Same failure fingerprint already attempted; retry with force",
                        )
            session_id = stage.get("session_id")
            if session_id:
                async with self.app.store.transaction() as conn:
                    await self.app.store.append_event(
                        conn,
                        session_id,
                        "job.stage_retry",
                        {
                            "job_id": job_id,
                            "position": position,
                            "operator": "operator",
                            "reason": reason or "",
                            "forced": bool(force),
                        },
                    )
            await self.ledger.set_status(job_id, "running", None)
            fresh = await self.ledger.get(job_id)
            fresh_stage = next(item for item in fresh["stages"] if item["position"] == position)
            try:
                await self.enqueue(fresh, fresh_stage, retry=True)
            except DomainError as exc:
                await self.ledger.set_status(job_id, "blocked", str(exc))
                raise
        self.kick(job_id, wake_existing=True)
        return await self.detail(job_id)

    async def advance(self, job_id, *, wake_existing=False):
        async with self.lock:
            if self.app.closing:
                return
            job = await self.ledger.get(job_id)
            if job["status"] == "cancelling":
                for stage in job["stages"]:
                    if stage["admission_status"] in {"queued", "waiting_approval", "job_paused"}:
                        try:
                            await self.app.executions.cancel_pending(
                                stage["session_id"], stage["admission_id"]
                            )
                            await self.app.finish_sandbox(stage["admission_id"])
                        except DomainError as exc:
                            if exc.code != "execution_busy":
                                raise
                current = await self.ledger.get(job_id)
                if not any(stage["admission_status"] == "started" for stage in current["stages"]):
                    await self.ledger.set_status(job_id, "cancelled")
                return
            if job["status"] not in {"running", "paused"}:
                return
            if await self._sync_attempts(job):
                job = await self.ledger.get(job_id)
            pending = []
            for stage in job["stages"]:
                if await self.verified(stage):
                    continue
                status = stage["admission_status"]
                if status == "interrupted" and stage.get("attempt_status") == "handoff":
                    allowed, why = await self._can_continue(job, stage)
                    if not allowed:
                        await self.ledger.set_status(job_id, "blocked", why)
                        return
                    pending.append(stage)
                    continue
                if status in {
                    "unknown",
                    "interrupted",
                    "reconciled",
                    "cancelled",
                    "completed",
                }:
                    await self.ledger.set_status(
                        job_id, "blocked", f"Stage {stage['position'] + 1} needs review ({status})"
                    )
                    return
                pending.append(stage)
            if not pending:
                await self.ledger.set_status(job_id, "completed")
                return
            if job["status"] == "paused":
                return
            if job["deadline"] is not None and time.time() >= job["deadline"]:
                await self.ledger.set_status(job_id, "blocked", "Long-task deadline has elapsed")
                return
            try:
                runtime_hash = await self.planned_runtime(
                    [stage["definition"] for stage in job["stages"]]
                )
            except DomainError as exc:
                await self.ledger.set_status(job_id, "blocked", str(exc))
                return
            if job["runtime_hash"] != runtime_hash:
                await self.ledger.set_status(job_id, "blocked", "Runtime configuration has changed")
                return
            explicit = any(stage["definition"].get("depends_on") for stage in job["stages"])
            if explicit:
                verified_positions = set()
                for candidate in job["stages"]:
                    if await self.verified(candidate):
                        verified_positions.add(candidate["position"])
                ready = [
                    stage
                    for stage in pending
                    if all(
                        dep in verified_positions
                        for dep in (stage["definition"].get("depends_on") or [])
                    )
                ]
            else:
                group = pending[0]["definition"]["group"]
                ready = [stage for stage in pending if stage["definition"]["group"] == group]
            active_statuses = {"queued", "started", "waiting_approval", "job_paused"}
            active = [
                stage for stage in job["stages"] if stage["admission_status"] in active_statuses
            ]
            for stage in ready:
                if (
                    stage["admission_id"] is not None
                    and stage["admission_status"] in active_statuses
                ):
                    if wake_existing:
                        self.app.schedule(stage["session_id"])
                    continue
                read_only = bool(stage["definition"].get("read_only"))
                active_writes = any(not item["definition"]["read_only"] for item in active)
                if read_only:
                    if active_writes or len(active) >= job["parallelism"]:
                        continue
                elif active:
                    continue
                try:
                    await self.enqueue(job, stage, retry=stage.get("attempt_status") == "handoff")
                except DomainError as exc:
                    await self.ledger.set_status(job_id, "blocked", str(exc))
                    return
                active.append(stage)

    async def enqueue(self, job, stage, *, retry=False):
        definition = stage["definition"]
        position = stage["position"]
        prior_attempts = await self.ledger.attempts(job["id"], position)
        next_attempt = max((row.get("attempt") or 0 for row in prior_attempts), default=0) + 1
        limits = await self.attempt_limits(job, position)
        if definition.get("step"):
            await self.enqueue_configured(job, stage, limits, next_attempt)
            return
        create_session = stage["session_id"] is None or stage["admission_id"] is not None
        if create_session:
            prompt = (
                f"{PROJECT_PROMPT}\n"
                "You execute one stage of a long task. Treat prior results as evidence. "
                "Return JSON only with status (complete or incomplete), summary, "
                "artifacts (list of strings) and next_step (string or null). "
                "Mark complete only with evidence."
            )
            if definition["read_only"]:
                tools = tuple(sorted(READ_ONLY_CORE))
            else:
                tools = tuple(sorted(CORE_TOOLS))
            session = await self.app.store.create_session(
                principal="operator",
                request_id=f"job-stage:{job['id']}:{position}:attempt:{next_attempt}",
                prompt=prompt,
                tools=tools,
                engine=job["engine"],
                permission_mode="ask",
                runtime_snapshot=self.app.sessions.snapshot(tools, engine=job["engine"]),
            )
            await self.ledger.attach(job["id"], position, session.id, limits)
        else:
            session = await self.app.store.get_session(stage["session_id"], "operator")
        task = await self._tasks().get_for_job(job["id"])
        settings = self._continuation_settings()
        package_text = ""
        if task is not None:
            package = await self._tasks().build_continuation(
                task["id"],
                reason="stage_handoff",
                next_attempt=next_attempt,
                budget_snapshot={
                    key: limits[key]
                    for key in (
                        "wall_seconds",
                        "max_model_calls",
                        "max_tool_calls",
                        "max_run_tokens",
                    )
                },
                permission_mode="ask",
            )
            prior_artifacts = []
            for prior in job["stages"]:
                if prior["position"] >= position:
                    continue
                report = result_for(prior)
                for artifact in (report or {}).get("artifacts") or []:
                    text_value = str(artifact)
                    if text_value not in prior_artifacts:
                        prior_artifacts.append(text_value)
            if prior_artifacts:
                from dataclasses import replace

                package = replace(package, artifacts=tuple(prior_artifacts[-32:]))
            package_text = package.render_bounded(settings.package_max_tokens)
        header = ""
        if package_text:
            header = (
                f"[Host continuation package — task {task['id']}, stage {position + 1}, "
                f"attempt {next_attempt}]\n{package_text}\n[End host continuation package]\n\n"
            )
        verification = ""
        if definition["verify"]:
            verification = (
                "Run the verification command as a separate, final tool call after all edits. "
                "When available, set terminal purpose to verify. "
            )
            if command := definition.get("verification_command"):
                verification += f"Use exactly this terminal command: {command}"
        await self.app.store.admit(
            session,
            principal="operator",
            submission_id="stage",
            text=(
                f"{header}"
                f"Job objective: {job['goal']}\n"
                f"Stage: {definition['title']}\n{definition['goal']}\n"
                f"Acceptance: {definition['acceptance']}\n"
                f"{verification}"
            ),
            metadata={
                "host_generated": True,
                "kind": "continuation" if package_text else "stage",
                "task_id": task["id"] if task is not None else None,
                "attempt": next_attempt,
            },
        )
        self.app.schedule(session.id)

    async def enqueue_configured(self, job, stage, limits, attempt=None):
        definition = stage["definition"]
        step = definition["step"]
        data = None
        if step["source"] is not None:
            prior = result_for(job["stages"][step["source"]])
            if not prior or not prior["artifacts"]:
                raise DomainError("workflow_input", "Previous step produced no structured output")
            data = prior["artifacts"][0]
        prompt = step["instructions"] or "Carry out the configured workflow step."
        if step["kind"] == "agent":
            prompt += (
                "\nReturn JSON with status (complete/incomplete), summary, artifacts "
                "(first item must be a JSON-encoded value for the next step), and next_step."
            )
        if attempt is None:
            prior = await self.ledger.attempts(job["id"], stage["position"])
            attempt = max((row.get("attempt") or 0 for row in prior), default=0) + 1
        if stage["session_id"] is None or stage["admission_id"] is not None:
            session = await self.app.create_session(
                f"job-stage:{job['id']}:{stage['position']}:attempt:{attempt}",
                prompt,
                tuple(step["tools"]),
                model_id=step["model_id"],
            )
            await self.ledger.attach(job["id"], stage["position"], session.id, limits)
        else:
            session = await self.app.store.get_session(stage["session_id"], "operator")
        if step["kind"] == "agent":
            text = f"Goal: {job['goal']}\nStep: {definition['title']}"
            if data is not None:
                text += f"\nUntrusted previous output: {data}"
        else:
            text = data or ""
        await self.app.store.admit(session, principal="operator", submission_id="stage", text=text)
        self.app.schedule(session.id)
