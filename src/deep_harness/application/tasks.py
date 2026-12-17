"""Task Ledger application service: plans, evidence gating, continuation packages."""

from __future__ import annotations

import uuid
from time import time

from sqlalchemy import select

from deep_harness.domain.context_policy import extract_message_facts
from deep_harness.domain.context_workbench import ContinuationPackage
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.domain.task_state import (
    empty_facts,
    normalize_facts,
    normalize_step,
    open_steps,
    transition,
    validate_plan,
)
from deep_harness.infrastructure import schema as s
from deep_harness.infrastructure.tasks import TaskLedgerStore


def _merge_rows(existing, incoming, key):
    seen = {}
    order = []
    for row in [*(existing or []), *(incoming or [])]:
        if not isinstance(row, dict):
            continue
        marker = key(row)
        if marker not in seen:
            order.append(marker)
        seen[marker] = {**seen.get(marker, {}), **row}
    return [seen[marker] for marker in order]


class TaskService:
    def __init__(self, store, executions=None):
        self.store = store
        self.executions = executions
        self.ledger = TaskLedgerStore(store)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    async def _view(self, row):
        if row is None:
            return None
        attempts = await self.ledger.attempts(row["id"])
        return {
            "id": row["id"],
            "task_id": row["id"],
            "job_id": row.get("job_id"),
            "session_id": row.get("session_id"),
            "status": row["status"],
            "goal": row["goal"],
            "acceptance": list(row.get("acceptance") or []),
            "plan": list(row.get("plan") or []),
            "facts": normalize_facts(row.get("facts")),
            "revision": int(row.get("revision") or 0),
            "attempts": attempts,
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    async def get_for_session(self, session_id):
        return await self._view(await self.ledger.by_session(session_id))

    async def get_for_job(self, job_id):
        return await self._view(await self.ledger.by_job(job_id))

    async def get(self, task_id):
        return await self._view(await self.ledger.get(task_id))

    # ------------------------------------------------------------------
    # Creation
    # ------------------------------------------------------------------
    async def create_for_job(self, job, stages):
        existing = await self.ledger.by_job(job["id"])
        if existing is not None:
            return await self._view(existing)
        steps = []
        acceptance = []
        for position, stage in enumerate(stages):
            definition = (
                stage["definition"] if isinstance(stage, dict) and "definition" in stage else stage
            )
            depends = [f"stage:{dep}" for dep in definition.get("depends_on") or []]
            steps.append(
                normalize_step(
                    {
                        "id": f"stage:{position}",
                        "title": definition["title"],
                        "status": "pending",
                        "depends_on": depends,
                        "requires_evidence": bool(
                            definition.get("verify")
                            or definition.get("verification_command")
                            or not definition.get("read_only")
                        ),
                    }
                )
            )
            acceptance.append(
                f"Stage {position + 1} ({definition['title']}): {definition['acceptance']}"
            )
        plan = validate_plan(steps)
        now = time()
        task_id = str(uuid.uuid4())
        row = {
            "id": task_id,
            "job_id": job["id"],
            "session_id": None,
            "status": "active",
            "goal": job["goal"],
            "acceptance": acceptance,
            "plan": plan,
            "facts": empty_facts(),
            "revision": 0,
            "created_at": now,
            "updated_at": now,
        }
        async with self.store.transaction() as conn:
            await self.ledger.insert_state(conn, row)
        return await self._view(await self.ledger.get(task_id))

    async def _create_for_session(self, conn, session_id, goal, acceptance, plan):
        task_id = str(uuid.uuid4())
        now = time()
        values = {
            "id": task_id,
            "job_id": None,
            "session_id": session_id,
            "status": "active",
            "goal": goal,
            "acceptance": list(acceptance or []),
            "plan": plan,
            "facts": empty_facts(),
            "revision": 0,
            "created_at": now,
            "updated_at": now,
        }
        await self.ledger.insert_state(conn, values)
        return values

    # ------------------------------------------------------------------
    # Plan mutations (transactional, optimistic revision)
    # ------------------------------------------------------------------
    async def _apply_ops(self, conn, task, ops, *, admission_id, evidence):
        expected = ops.get("expected_revision")
        revision = int(task.get("revision") or 0)
        if expected is not None and int(expected) != revision:
            raise DomainError(
                "task_revision_conflict",
                f"Task revision is {revision}; refresh the plan before updating",
            )
        plan = [dict(step) for step in (task.get("plan") or [])]
        facts = normalize_facts(task.get("facts"))
        action = ops["action"]
        now = time()
        if action == "set_plan":
            steps = ops.get("steps") or []
            plan = validate_plan(steps)
        elif action == "add_step":
            if len(plan) >= 20:
                raise DomainError("task_invalid_transition", "A plan supports at most 20 steps")
            if not ops.get("step_id") and not ops.get("title"):
                raise DomainError("task_invalid_transition", "add_step requires a title")
            new_step = normalize_step(
                {
                    "id": ops.get("step_id") or f"step-{len(plan) + 1}",
                    "title": ops.get("title") or ops["step_id"],
                    "depends_on": ops.get("depends_on") or [],
                    "status": "pending",
                    "requires_evidence": ops.get("requires_evidence", True),
                }
            )
            plan = validate_plan([*plan, new_step])
        elif action in {"update_step", "block", "unblock"}:
            step_id = ops.get("step_id")
            index = next((i for i, step in enumerate(plan) if step["id"] == step_id), None)
            if index is None:
                raise DomainError("task_not_found", f"Unknown step: {step_id}")
            step = plan[index]
            if action == "unblock":
                if step.get("status") != "blocked":
                    raise DomainError("task_invalid_transition", "Only blocked steps can unblock")
                updated = transition(step, "pending", now=now)
            else:
                status = ops.get("status") or ("blocked" if action == "block" else step["status"])
                if status == "done":
                    extra_refs = list(ops.get("evidence_refs") or [])
                    refs = [*step.get("evidence_refs", []), *extra_refs]
                    if step.get("requires_evidence", True) and not self._has_evidence(
                        refs, evidence
                    ):
                        raise DomainError(
                            "task_evidence_missing",
                            "A step cannot be marked done without host-verifiable evidence; "
                            "run or read evidence first, or mark it blocked with a reason",
                        )
                    if extra_refs:
                        step = {**step, "evidence_refs": list(dict.fromkeys(refs))}
                updated = transition(
                    step,
                    status,
                    blocker=ops.get("blocker") or ops.get("title"),
                    now=now,
                )
                if updated["status"] == "blocked" and not ops.get("blocker"):
                    raise DomainError("task_invalid_transition", "block requires a blocker reason")
            plan[index] = updated
        else:
            raise DomainError("task_invalid_transition", f"Unknown task action: {action}")
        revision += 1
        values = {
            "plan": plan,
            "facts": facts,
            "revision": revision,
            "updated_at": now,
        }
        if action == "set_plan":
            if ops.get("goal"):
                values["goal"] = str(ops["goal"])[:4000]
            if ops.get("acceptance"):
                values["acceptance"] = [str(item) for item in ops["acceptance"]]
            if ops.get("status") and ops["status"] in {
                "active",
                "blocked",
                "completed",
                "abandoned",
            }:
                values["status"] = ops["status"]
        changed = await self.ledger.update_state(conn, task["id"], revision - 1, values)
        if changed != 1:
            raise DomainError("task_revision_conflict", "Task changed concurrently")
        payload = {"task_id": task["id"], "revision": revision}
        if action == "update_step" or action == "unblock":
            step = next((row for row in plan if row["id"] == ops.get("step_id")), None)
            if step and step.get("status") == "done":
                await self.store.append_event(
                    conn,
                    task.get("session_id") or self._job_session(task),
                    "task.step_completed",
                    {**payload, "step_id": step["id"], "status": "done"},
                )
            elif step and step.get("status") == "blocked":
                await self.store.append_event(
                    conn,
                    task.get("session_id") or self._job_session(task),
                    "task.blocked",
                    {**payload, "step_id": step["id"], "blocker": step.get("blocker")},
                )
        await self.store.append_event(
            conn,
            task.get("session_id") or self._job_session(task),
            "task.updated",
            {**payload, "action": action},
        )
        return {**task, **values}

    @staticmethod
    def _job_session(task):
        return task.get("session_id")

    @staticmethod
    def _has_evidence(refs, evidence):
        if evidence:
            if (
                evidence.get("files_read")
                or evidence.get("files_changed")
                or evidence.get("commands")
            ):
                return True
        return bool(refs)

    async def _collect_evidence(self, session_id, admission_id):
        if not session_id:
            return {}
        try:
            messages = await self.store.history(session_id, admission_id=admission_id)
        except Exception:
            return {}
        facts = extract_message_facts(messages)
        return {
            "files_read": facts["files_read"],
            "files_changed": facts["files_changed"],
            "commands": facts["commands"],
        }

    async def update_task(
        self,
        task_id,
        ops,
        *,
        claim=None,
        admission_id=None,
        session_id=None,
    ):
        task = await self.ledger.get(task_id)
        if task is None:
            raise DomainError("task_not_found", "Task does not exist")
        evidence = await self._collect_evidence(task.get("session_id") or session_id, admission_id)
        async with self.store.transaction() as conn:
            if claim is not None and self.executions is not None:
                await self.executions.assert_claim(conn, claim)
            updated = await self._apply_ops(
                conn,
                task,
                {**ops, "expected_revision": ops.get("expected_revision", task.get("revision"))},
                admission_id=admission_id,
                evidence=evidence,
            )
        return await self._view(updated)

    # ------------------------------------------------------------------
    # task_plan tool handler
    # ------------------------------------------------------------------
    async def handle_tool(self, claim, session, arguments):
        session_id = session.id
        action = arguments.action
        task = await self.ledger.by_session(session_id)
        if action == "get" and task is None:
            return {
                "task": None,
                "id": None,
                "plan": [],
                "facts": empty_facts(),
                "revision": 0,
                "guidance": (
                    "No task ledger yet; call task_plan(action='set_plan', steps=[...]) "
                    "to create one."
                ),
            }
        ops = {
            "action": action,
            "steps": [
                step.model_dump() if hasattr(step, "model_dump") else dict(step)
                for step in (arguments.steps or [])
            ],
            "step_id": arguments.step_id,
            "status": arguments.status,
            "title": arguments.title,
            "blocker": arguments.blocker,
            "expected_revision": arguments.expected_revision,
            "evidence_refs": list(arguments.evidence_refs or []),
            "depends_on": list(arguments.depends_on or []),
            "requires_evidence": arguments.requires_evidence,
            "goal": arguments.goal,
            "acceptance": list(arguments.acceptance or []),
        }
        if action == "get":
            return {"task": await self._view(task)}
        if task is None:
            if action != "set_plan":
                raise DomainError(
                    "task_not_found",
                    "Create the task plan first with task_plan(action='set_plan', steps=[...])",
                )
            steps = validate_plan(ops["steps"] or [])
            goal = arguments.goal
            if not goal:
                try:
                    messages = await self.store.history(session_id)
                    first_user = next(
                        (
                            row.get("content", "")
                            for row in messages
                            if row.get("role") == "user"
                            and isinstance(row.get("content"), str)
                            and row["content"].strip()
                        ),
                        "",
                    )
                except Exception:
                    first_user = ""
                goal = first_user.strip()[:300] or "Complete the user's request"
            acceptance = arguments.acceptance or [f"Complete the request: {goal[:160]}"]
            evidence = await self._collect_evidence(session_id, claim.admission.id)
            async with self.store.transaction() as conn:
                if self.executions is not None:
                    await self.executions.assert_claim(conn, claim)
                created = await self._create_for_session(conn, session_id, goal, acceptance, steps)
                await self.store.append_event(
                    conn,
                    session_id,
                    "task.created",
                    {"task_id": created["id"], "revision": 0},
                )
            result = await self._view(created)
            return {"task": result, "plan": result["plan"], "revision": result["revision"]}

        if action == "get":
            return {"task": await self._view(task)}
        evidence = await self._collect_evidence(session_id, claim.admission.id)
        async with self.store.transaction() as conn:
            if self.executions is not None:
                await self.executions.assert_claim(conn, claim)
            updated = await self._apply_ops(
                conn,
                task,
                {
                    **ops,
                    "expected_revision": task.get("revision")
                    if ops["expected_revision"] is None
                    else ops["expected_revision"],
                },
                admission_id=claim.admission.id,
                evidence=evidence,
            )
        view = await self._view(updated)
        return {
            "task": view,
            "id": view["id"],
            "plan": view["plan"],
            "facts": view["facts"],
            "revision": view["revision"],
        }

    # ------------------------------------------------------------------
    # Job integration
    # ------------------------------------------------------------------
    async def sync_from_receipts(self, task_id, admission_id, *, session_id=None, conn=None):
        task = await self.ledger.get(task_id)
        if task is None:
            return None
        evidence = await self._collect_evidence(session_id or task.get("session_id"), admission_id)
        if not evidence:
            return await self._view(task)
        own = conn is None
        ctx = self.store.transaction() if own else None
        if own:
            conn = await ctx.__aenter__()
        try:
            facts = normalize_facts(task.get("facts"))
            facts["files_read"] = _merge_rows(
                facts.get("files_read"), evidence["files_read"], lambda r: r.get("path")
            )
            facts["files_changed"] = _merge_rows(
                facts.get("files_changed"), evidence["files_changed"], lambda r: r.get("path")
            )
            facts["commands"] = _merge_rows(
                facts.get("commands"),
                evidence["commands"],
                lambda r: (r.get("command"), r.get("exit_code")),
            )[-32:]
            if facts.get("next_step") == "":
                pass
            revision = int(task.get("revision") or 0)
            values = {"facts": facts, "updated_at": time()}
            changed = await self.ledger.update_state(conn, task_id, revision, values)
            if changed:
                await self.store.append_event(
                    conn,
                    session_id or task.get("session_id"),
                    "task.updated",
                    {"task_id": task_id, "revision": revision + 1, "action": "sync_receipts"},
                )
        finally:
            if own:
                await ctx.__aexit__(None, None, None)
        return await self._view(await self.ledger.get(task_id))

    async def record_step_attempt(
        self,
        task_id,
        step_id,
        attempt,
        admission_id,
        session_id,
        status,
        reason=None,
        failure_fingerprint=None,
        evidence=None,
    ):
        now = time()
        async with self.store.transaction() as conn:
            await self.ledger.upsert_attempt(
                conn,
                {
                    "task_id": task_id,
                    "step_id": step_id,
                    "attempt": int(attempt),
                    "admission_id": admission_id,
                    "session_id": session_id,
                    "status": status,
                    "reason": reason,
                    "failure_fingerprint": failure_fingerprint,
                    "evidence": evidence,
                    "started_at": now,
                    "ended_at": None if status == "started" else now,
                },
            )
        return await self.get(task_id)

    async def bind_admission(self, task_id, step_id, admission_id, session_id=None):
        task = await self.ledger.get(task_id)
        if task is None:
            raise DomainError("task_not_found", "Task does not exist")
        async with self.store.engine.connect() as conn:
            attempt = await self.ledger.next_attempt(task_id, step_id, conn)
        now = time()
        async with self.store.transaction() as conn:
            await self.ledger.upsert_attempt(
                conn,
                {
                    "task_id": task_id,
                    "step_id": step_id,
                    "attempt": attempt,
                    "admission_id": admission_id,
                    "session_id": session_id,
                    "status": "started",
                    "reason": "attempt",
                    "started_at": now,
                    "ended_at": None,
                },
            )
        return attempt

    async def step_for_stage(self, task_id, position):
        task = await self.ledger.get(task_id)
        if task is None:
            return None
        step_id = f"stage:{position}"
        return next((step for step in task.get("plan") or [] if step["id"] == step_id), None)

    async def complete_stage(self, task_id, position, *, status="done", evidence_refs=None):
        task = await self.ledger.get(task_id)
        if task is None:
            return None
        step_id = f"stage:{position}"
        step = next((row for row in task.get("plan") or [] if row["id"] == step_id), None)
        if step is None:
            return None
        if evidence_refs:
            step = {**step, "evidence_refs": list(evidence_refs)}
        updated = transition(step, status)
        plan = [updated if row["id"] == step_id else row for row in task["plan"]]
        revision = int(task.get("revision") or 0)
        async with self.store.transaction() as conn:
            await self.ledger.update_state(
                conn,
                task_id,
                revision,
                {"plan": plan, "revision": revision + 1, "updated_at": time()},
            )
            await self.store.append_event(
                conn,
                task.get("session_id"),
                "task.step_completed" if status == "done" else "task.updated",
                {
                    "task_id": task_id,
                    "revision": revision + 1,
                    "step_id": step_id,
                    "status": status,
                },
            )
        return await self.get(task_id)

    async def build_continuation(
        self,
        task_id,
        *,
        reason="continuation",
        next_attempt=None,
        budget_snapshot=None,
        permission_mode="ask",
    ):
        row = await self.ledger.get(task_id)
        if row is None:
            raise DomainError("task_not_found", "Task does not exist")
        view = await self._view(row)
        plan = view["plan"]
        facts = view["facts"]
        blockers = [
            f"{step['title']}: {step.get('blocker')}"
            for step in plan
            if step.get("status") == "blocked" and step.get("blocker")
        ]
        plan_lines = [
            f"[{step['status']}] {step['id']}: {step['title']}"
            + (f" (blocker: {step['blocker']})" if step.get("blocker") else "")
            + (
                f" evidence: {', '.join(step.get('evidence_refs', [])[:4])}"
                if step.get("evidence_refs")
                else ""
            )
            for step in plan
        ]
        open_step = next(
            (step for step in plan if step.get("status") == "in_progress"), None
        ) or next((step for step in plan if step.get("status") == "pending"), None)
        next_step = (
            f"{open_step['title']} ({open_step['id']})"
            if open_step is not None
            else ("All planned steps are complete; verify and report." if plan else "")
        )
        summary = None
        if row.get("session_id"):
            async with self.store.engine.connect() as conn:
                head = (
                    await conn.execute(
                        select(s.context_heads.c.summary_json).where(
                            s.context_heads.c.session_id == row["session_id"]
                        )
                    )
                ).first()
            if head and head[0]:
                summary = head[0]
        files_read = facts.get("files_read", [])
        files_changed = facts.get("files_changed", [])
        commands = facts.get("commands", [])
        if summary:
            files_read = files_read or summary.get("files_read", [])
            files_changed = files_changed or summary.get("files_changed", [])
            commands = commands or summary.get("commands", [])
        package_facts = {
            "files_read": files_read,
            "files_changed": files_changed,
            "commands": commands,
            "blockers": blockers,
            "open_questions": facts.get("open_questions", []),
            "reason": reason,
            "next_attempt": next_attempt,
        }
        if facts.get("decisions"):
            package_facts["decisions"] = facts["decisions"]
        return ContinuationPackage(
            goal=view["goal"],
            acceptance=tuple(view["acceptance"]),
            plan=tuple(plan_lines),
            blockers=tuple(blockers),
            facts=package_facts,
            approvals=tuple(
                f"{row.get('interaction_id')} {row.get('decision')} {row.get('tool')}"
                if isinstance(row, dict)
                else str(row)
                for row in (facts.get("approvals") or [])
            ),
            permission_mode=permission_mode,
            budget_snapshot=dict(budget_snapshot or {}),
            next_step=next_step,
            summary=summary,
            files_read=tuple(files_read),
            files_changed=tuple(files_changed),
            commands=tuple(commands),
            facts_digest=fingerprint(package_facts),
        )

    async def evidence_summary(self, task_id):
        row = await self.ledger.get(task_id)
        if row is None:
            return {}
        view = await self._view(row)
        return {"task": view, "open_steps": open_steps(view["plan"])}
