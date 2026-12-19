"""Composition root: one owner per profile, persistent checkpoints, request-independent work."""

import asyncio
import json
import logging
import time
from contextlib import AsyncExitStack, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from filelock import FileLock, Timeout
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from deep_harness.application.capabilities import derive_grants
from deep_harness.application.coding_evidence import coding_evidence, reading_evidence
from deep_harness.application.config import (
    ContextSettings,
    ExecutionSettings,
    TelemetrySettings,
    load_context_settings,
    load_stop_gate_settings,
)
from deep_harness.application.curation import CurationService, auto_curation_enabled
from deep_harness.application.deliverables import MarkdownDeliveries
from deep_harness.application.development_processes import DevelopmentProcesses
from deep_harness.application.hooks import HookBus
from deep_harness.application.jobs import JobService
from deep_harness.application.lifecycle import drain_tasks, mutation
from deep_harness.application.rewind import RewindLedger
from deep_harness.application.schedules import ScheduleService
from deep_harness.application.scopes import ProfileResolver
from deep_harness.application.session_deletion import SessionDeletion
from deep_harness.application.session_runtime import SessionRuntime
from deep_harness.application.tools import TOOL_ARGUMENTS, tool_definitions
from deep_harness.application.workspace import (
    CODING_RESEARCH_TOOLS,
    CODING_TOOLS,
    READ_TOOLS,
)
from deep_harness.domain.context_policy import ContextPolicy
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.images import MAX_IMAGES
from deep_harness.domain.models import DomainError
from deep_harness.domain.shell_contract import TERMINAL_TOOL
from deep_harness.infrastructure.archives import create_archive, restore_archive
from deep_harness.infrastructure.artifacts import ArtifactStore
from deep_harness.infrastructure.change_bundles import BundleStore
from deep_harness.infrastructure.delegations import DelegationLedger
from deep_harness.infrastructure.delivery import ImportedDelivery, TaskDelivery
from deep_harness.infrastructure.executions import ExecutionLedger
from deep_harness.infrastructure.knowledge import (
    KnowledgeStore,
    parse_standard_skill,
    render_prompt_layered,
)
from deep_harness.infrastructure.leases import acquire_lease
from deep_harness.infrastructure.permissions import change_permissions
from deep_harness.infrastructure.receipts import ReceiptLedger
from deep_harness.infrastructure.reconciliation import reconcile
from deep_harness.infrastructure.session_management import SessionManagement
from deep_harness.infrastructure.store import BusinessStore
from deep_harness.infrastructure.task_workspaces import TaskWorkspaces, finish_io, workspace_lease
from deep_harness.infrastructure.telemetry import JsonLinesExporter, TelemetryService
from deep_harness.infrastructure.web import WebClient
from deep_harness.infrastructure.web.settings import WebSettings
from deep_harness.runtime.context import ContextProjector
from deep_harness.runtime.deep import HarnessRuntime
from deep_harness.runtime.delivery_graph import dispatch_delivery
from deep_harness.runtime.mcp import McpRegistry
from deep_harness.runtime.models import DiagnosticModel
from deep_harness.runtime.standard import StandardRuntime
from deep_harness.runtime.workflow import WorkflowModel
from deep_harness.server_config import number

SHUTDOWN_GRACE_SECONDS = number("lifecycle.shutdown_grace_seconds")


logger = logging.getLogger(__name__)


class ProfileApplication:
    def __init__(
        self,
        scope,
        model,
        *,
        recover_queued=True,
        execution_limits=None,
        mcp_objects=None,
        web_settings=None,
        web_client=None,
        models=None,
        run_slots=None,
        connectors=None,
        executor=None,
        upload_limit=None,
        telemetry_settings=None,
        context_settings=None,
    ):
        self.scope = scope
        self.workspaces = TaskWorkspaces(scope)
        self.development = DevelopmentProcesses()
        self.model = model
        self.models = models
        self.run_slots = run_slots
        self.executor = executor
        self.owner = str(uuid4())
        self.store = BusinessStore(scope.home, scope.profile_id)
        self.session_management = SessionManagement(self.store)
        self.session_deletion = SessionDeletion(self, self.session_management)
        self.artifacts = ArtifactStore(self.store, upload_limit) if upload_limit else None
        self.markdown_deliveries = MarkdownDeliveries(self.artifacts)
        self.executions = ExecutionLedger(self.store)
        self.jobs = JobService(self)
        self.schedules = ScheduleService(self)
        self.delegations = DelegationLedger(self.store, self.executions)
        self.receipts = ReceiptLedger(self.store, self.executions)
        self.telemetry_settings = telemetry_settings or TelemetrySettings()
        exporter = None
        if self.telemetry_settings.enabled:
            exporter = JsonLinesExporter(scope.home / "telemetry" / "traces.jsonl")
        self.telemetry = TelemetryService(
            self.store,
            capture_content=self.telemetry_settings.capture_content,
            profile_id=scope.profile_id,
            exporter=exporter,
        )
        self.knowledge = KnowledgeStore(self.store)
        self.hook_bus = HookBus()
        self.rewind_ledger = RewindLedger(scope.workspace, scope.home / "rewind")
        self.curator = CurationService(self.store, model)
        self.auto_curate = False
        self.mcp = McpRegistry(scope, objects=mcp_objects, connectors=connectors)
        self.web = web_client or WebClient(web_settings or WebSettings())
        self.limits = execution_limits or ExecutionSettings()
        self.context_settings = context_settings or load_context_settings()
        self.sessions = SessionRuntime(
            self.store,
            scope,
            model,
            self.limits,
            self.mcp,
            self.web.settings,
            models,
            context_settings=self.context_settings,
        )
        self.resources = AsyncExitStack()
        self.tasks: set[asyncio.Task] = set()
        self.drains: dict[str, asyncio.Task] = {}
        self.wakeups: set[str] = set()
        self.locks: dict[str, asyncio.Lock] = {}
        self.saver = None
        self.closing = False
        self.closed = False
        self.recover_queued = recover_queued
        self.control = asyncio.Lock()
        self.maintenance = False
        self.mutations: set[asyncio.Task] = set()
        self.active: dict[str, asyncio.Task] = {}
        self.preparing: dict[str, asyncio.Task] = {}
        # Admission ids cancelled by an explicit operator "stop". Used at the
        # CancelledError boundary to settle as a clean terminal state instead of
        # the conservative "unknown" used for involuntary cancellation.
        self.stopping: set[str] = set()

    async def start(self):
        lease = await acquire_lease(self.scope)
        self.resources.callback(lease.release)
        self.resources.push_async_callback(self.mcp.close)
        self.resources.push_async_callback(self.web.close)
        try:
            await asyncio.to_thread(self.scope.home.mkdir, parents=True, exist_ok=True)
            self.auto_curate = auto_curation_enabled(self.scope.home)
            lock = FileLock(self.scope.home / "owner.lock", thread_local=False)
            try:
                await asyncio.to_thread(lock.acquire, timeout=0)
            except Timeout as exc:
                raise DomainError(
                    "owner_exists", "Another process already owns this profile"
                ) from exc
            self.resources.callback(lock.release)
            self.resources.push_async_callback(self.store.close)
            await self.store.open()
            await self.store.bind_workspace(self.scope.workspace)
            if self.artifacts is not None:
                await self.artifacts.open()
            self.saver = await self.resources.enter_async_context(
                AsyncSqliteSaver.from_conn_string(str(self.scope.home / "checkpoints.db"))
            )
            await self.saver.setup()
            for session_id in await self.session_management.pending():
                self.session_deletion.schedule(session_id)
            queued = await self.executions.recover()
            await self.delegations.reconcile_background()
            for session_id in queued if self.recover_queued else ():
                self.schedule(session_id)
            decided = await self.receipts.decided_waiting() if self.recover_queued else ()
            for pending in decided:
                self.schedule(pending["session_id"])
            if self.recover_queued:
                for job in await self.jobs.ledger.list(recoverable_only=True):
                    self.jobs.kick(job["id"], wake_existing=True)
            await self.schedules.start()
        except BaseException:
            await self.resources.aclose()
            raise
        return self

    async def close(self, grace_seconds=SHUTDOWN_GRACE_SECONDS):
        async with self.control:
            if self.closed:
                return
            self.closing = True
        async with self.jobs.lock:
            await self.jobs.ledger.pause_running()
        await self.schedules.stop()
        await drain_tasks(self.tasks | self.mutations, grace_seconds)
        await drain_tasks(self.tasks, 0)
        await self.development.close()
        await self.resources.aclose()
        self.closed = True

    @mutation
    async def create_session(
        self,
        request_id: str,
        prompt: str,
        tools: tuple[str, ...] | None = None,
        engine: str = "standard",
        permission_mode: str = "ask",
        extensions: tuple[str, ...] = (),
        mcp_tools: tuple[str, ...] = (),
        full_access_acknowledged: bool = False,
        model_id: str | None = None,
        workspace_mode=None,
        verification_command=None,
    ):
        coding_like = engine == "deep"
        managed_sandbox = self.scope.server_mode == "sandbox" and workspace_mode == "copy"
        if (workspace_mode or verification_command) and (
            not coding_like or (self.scope.server_mode and not managed_sandbox)
        ):
            raise DomainError("workspace_mode", "Workspace mode is unavailable for this task")
        if workspace_mode not in {None, "auto", "worktree", "copy", "in_place"}:
            raise DomainError("workspace_mode", "Unknown coding workspace mode")
        if permission_mode not in {"ask", "auto", "full"}:
            raise DomainError("permission_mode", "Unknown permission mode")
        if permission_mode == "full" and not full_access_acknowledged:
            raise DomainError(
                "full_access_acknowledgement_required",
                "Full access requires an explicit risk acknowledgement",
            )
        if engine not in {"standard", "deep"}:
            raise DomainError("unknown_engine", "Requested engine is not supported")
        delegation_tools = {"delegate_task", "check_delegation", "merge_delegations"}
        if tools is None:
            tools = derive_grants(extensions, mcp_tools)
            if engine != "deep":
                tools = tuple(name for name in tools if name not in delegation_tools)
        if engine != "deep" and set(tools) & delegation_tools:
            raise DomainError("tool_denied", "Delegation is available only in Deep sessions")
        if any(name not in TOOL_ARGUMENTS and not name.startswith("mcp__") for name in tools):
            raise DomainError("unknown_tool", "Requested tool is not supported")
        knowledge = await self.knowledge.snapshot()
        frozen_knowledge = knowledge if any(knowledge.values()) else None
        frozen_tools = tuple(sorted(set(tools)))
        if self.scope.server_mode:
            denied = {"save_memory"}
            if not managed_sandbox:
                denied.update({"write", "write_output", "edit", "apply_patch", *delegation_tools})
            if self.scope.server_mode != "sandbox":
                denied.add(TERMINAL_TOOL)
            if set(frozen_tools) & denied or permission_mode != "ask":
                raise DomainError(
                    "tool_denied", "Tool or permission mode is unavailable on the server"
                )
        mcp_catalog = await self.sessions.catalog_for(frozen_tools)
        snapshot_fields = {
            "engine": engine,
            "knowledge": frozen_knowledge,
            "mcp_catalog": mcp_catalog,
            "model_id": model_id,
            "coding_task": (
                {"mode": workspace_mode or "in_place", "verification_command": verification_command}
                if workspace_mode
                or verification_command
                or (coding_like and not self.scope.server_mode)
                else None
            ),
        }
        return await self.store.create_session(
            principal="operator",
            request_id=request_id,
            prompt=render_prompt_layered(prompt, knowledge),
            tools=frozen_tools,
            engine=engine,
            permission_mode=permission_mode,
            runtime_snapshot=self.sessions.snapshot(frozen_tools, **snapshot_fields),
        )

    @mutation
    async def submit(
        self, session_id: str, submission_id: str, text: str, *, artifact_ids=(), image_ids=()
    ):
        if self.closing:
            raise DomainError("draining", "Application is closing")
        session = await self.store.get_session(session_id, "operator")
        if await self.jobs.ledger.owner(session_id) is not None:
            raise DomainError("job_stage_managed", "Submit long-task stages from the job page")
        await self.sessions.validate(session)
        if not text.strip() and not image_ids:
            raise DomainError("input_empty", "Enter text or attach an image")
        if len(image_ids) > MAX_IMAGES or len(set((*image_ids, *artifact_ids))) != (
            len(image_ids) + len(artifact_ids)
        ):
            raise DomainError("invalid_attachments", "Use up to four distinct images per message")
        if image_ids:
            if self.artifacts is None:
                raise DomainError("artifact_not_found", "Images are unavailable")
            await self.sessions.require_vision(session)
            for image_id in image_ids:
                await self.artifacts.image(session.id, image_id)
        if artifact_ids:
            if self.artifacts is None:
                raise DomainError("artifact_not_found", "Attachments are unavailable")
            text = await self.artifacts.input_with_attachments(session_id, text, artifact_ids)
        admission = await self.store.admit(
            session,
            principal="operator",
            submission_id=submission_id,
            text=text,
            artifact_ids=artifact_ids,
            image_ids=image_ids,
        )
        self.schedule(session_id)
        return admission

    def schedule(self, session_id: str):
        if self.closing:
            return
        self.wakeups.add(session_id)
        if session_id not in self.drains:
            task = asyncio.create_task(self.drain_scheduled(session_id))
            self.drains[session_id] = task
            self.track(task)

    @mutation
    async def publish_attachment(self, session_id, chunks, name, *, image=False):
        session = await self.store.get_session(session_id, "operator")
        if self.artifacts is None:
            raise DomainError("artifact_not_found", "Attachments are unavailable")
        if image:
            await self.sessions.require_vision(session)
            return await self.artifacts.publish_image(session_id, chunks, name)
        return await self.artifacts.publish(session_id, chunks, name)

    async def get_image(self, session_id, image_id):
        await self.store.get_session(session_id, "operator")
        if self.artifacts is None:
            raise DomainError("artifact_not_found", "Images are unavailable")
        return await self.artifacts.image(session_id, image_id)

    async def deliverables(self, session_id):
        await self.store.get_session(session_id, "operator")
        if self.artifacts is None:
            return []
        return await self.artifacts.deliverables(session_id)

    async def deliverable_text(self, artifact_id):
        if self.artifacts is None:
            raise DomainError("artifact_not_found", "Deliverables are unavailable")
        return await self.artifacts.raw_text(artifact_id)

    async def drain_scheduled(self, session_id: str):
        try:
            while session_id in self.wakeups and not self.closing:
                self.wakeups.discard(session_id)
                await self.drain(session_id)
        finally:
            self.wakeups.discard(session_id)
            self.drains.pop(session_id, None)
            if not self.closing:
                await self.jobs.after_session(session_id)

    @mutation
    async def create_job(self, plan):
        return await self.jobs.create(plan)

    @mutation
    async def command_job(
        self, job_id, action, *, position=None, evidence=None, force=False, reason=None
    ):
        return await self.jobs.command(
            job_id, action, position=position, evidence=evidence, force=force, reason=reason
        )

    def _operator_claim(self, session_id):
        return SimpleNamespace(
            admission=SimpleNamespace(
                id=f"operator:{uuid4()}", session_id=session_id, generation=0
            ),
            assertable=False,
        )

    async def _context_projector(self, session):
        binding = await self.sessions.policies.get(session.id)
        snapshot = (binding or {}).get("snapshot") or {}
        projection = snapshot.get("context_projection") or {}
        settings = projection.get("settings")
        policy = (
            ContextPolicy.from_settings(ContextSettings.model_validate(settings))
            if isinstance(settings, dict)
            else ContextPolicy.from_settings(self.context_settings)
        )
        model = SimpleNamespace(identity=dict(snapshot.get("model") or {}))
        return (
            ContextProjector(
                self.store,
                self.executions,
                self.limits,
                policy=policy,
                model=model,
                session=session,
            ),
            snapshot,
        )

    async def _require_idle(self, session_id):
        status = await self.store.session_status(session_id, "operator")
        busy = [
            admission
            for admission in status.get("active_admissions", [])
            if admission.status in {"queued", "started", "waiting_approval", "job_paused"}
        ]
        if busy:
            raise DomainError(
                "execution_busy", "Finish or cancel active work before this context operation"
            )
        return status

    async def context_view(self, session_id):
        status = await self.store.session_status(session_id, "operator")
        session = status["session"]
        projector, snapshot = await self._context_projector(session)
        snapshot_data = await projector.build_snapshot(self._operator_claim(session.id))
        events = await self.store.event_history(session_id)
        compacted = [event["payload"] for event in events if event["type"] == "context.compacted"]
        prefixes = [event["payload"] for event in events if event["type"] == "context.prefix"]
        handoffs = [event["payload"] for event in events if event["type"] == "run.handoff"]
        last = compacted[-1] if compacted else {}
        latest = status.get("latest_admission")
        pending_handoff = (
            handoffs[-1]
            if handoffs and latest is not None and latest.status == "interrupted"
            else None
        )
        hits = sum(1 for event in prefixes if event.get("hit"))
        invalidations = [
            event.get("invalidation") for event in prefixes if event.get("invalidation")
        ]
        return {
            "policy_version": snapshot_data["policy_version"],
            "revision": snapshot_data["revision"],
            "level": snapshot_data["level"],
            "summary": {
                "text": snapshot_data["summary"],
                "json": snapshot_data["summary_json"],
            },
            "tokens": {
                "projected_total_tokens": last.get("tokens_after", 0),
                "tokens_before": last.get("tokens_before", 0),
                "estimated": last.get("estimated", True),
                "level": last.get("level", snapshot_data["level"]),
            },
            "plan": {
                "revision": snapshot_data["revision"],
                "level": snapshot_data["level"],
                "dropped_ids": snapshot_data["dropped_ids"],
                "compactions": compacted[-20:],
            },
            "cache": {
                "observations": len(prefixes),
                "hits": hits,
                "hit_rate": round(hits / len(prefixes), 4) if prefixes else 0.0,
                "invalidations": invalidations[-20:],
            },
            "pending_handoff": pending_handoff,
        }

    async def compact_session(self, session_id, mode="soft"):
        if mode not in {"soft", "reset"}:
            raise DomainError("context_operation_invalid", "Compact mode must be soft or reset")
        async with self.locks.setdefault(session_id, asyncio.Lock()):
            status = await self._require_idle(session_id)
            session = status["session"]
            projector, snapshot = await self._context_projector(session)
            tools = snapshot.get("tools") or tool_definitions(session.tools)
            messages = await self.store.history(session_id)
            await projector.commit_reset(
                self._operator_claim(session_id),
                None,
                mode=mode,
                prompt=session.prompt,
                tools=tools,
                messages=messages,
            )
        return await self.context_view(session_id)

    async def continue_session(self, session_id, reason=None):
        async with self.locks.setdefault(session_id, asyncio.Lock()):
            status = await self._require_idle(session_id)
            latest = status.get("latest_admission")
            if latest is None or latest.status != "interrupted":
                raise DomainError(
                    "context_operation_invalid",
                    "Only an interrupted session can be continued; no interrupted admission found",
                )
            if any(
                effect.get("status") == "dispatched" for effect in status.get("active_effects", [])
            ):
                raise DomainError(
                    "context_has_unknown_effects",
                    "A dispatched effect is still awaiting reconciliation; resolve it first",
                )
            session = status["session"]
            projector, snapshot = await self._context_projector(session)
            tools = snapshot.get("tools") or tool_definitions(session.tools)
            messages = await self.store.history(session_id)
            from deep_harness.application.tasks import TaskService

            tasks = TaskService(self.store, self.executions)
            task = await tasks.get_for_session(session_id)
            package = None
            if task is not None:
                package = await tasks.build_continuation(
                    task["id"],
                    reason=reason or "operator_continue",
                    next_attempt=None,
                    permission_mode=session.permission_mode,
                )
            await projector.commit_reset(
                self._operator_claim(session_id),
                package,
                mode="reset",
                prompt=session.prompt,
                tools=tools,
                messages=messages,
                reason=reason or "operator_continue",
            )
        text = "Continue the interrupted work from the continuation package and task plan."
        if reason:
            text += f" Reason: {reason}"
        admission = await self.store.admit(
            session,
            principal="operator",
            submission_id=(
                "continue:"
                + fingerprint(
                    {"session": session_id, "latest": latest.id, "reason": reason or ""}
                )[:24]
            ),
            text=text,
            metadata={"host_generated": True, "kind": "continuation"},
        )
        self.schedule(session.id)
        return admission

    async def task_view(self, session_id):
        await self.store.get_session(session_id, "operator")
        from deep_harness.application.tasks import TaskService

        return await TaskService(self.store, self.executions).get_for_session(session_id)

    @mutation
    async def create_schedule(self, body):
        return await self.schedules.create(body)

    async def list_schedules(self):
        return await self.schedules.list()

    @mutation
    async def update_schedule(self, schedule_id, body):
        return await self.schedules.update(schedule_id, body)

    @mutation
    async def delete_schedule(self, schedule_id):
        return await self.schedules.delete(schedule_id)

    def track(self, task: asyncio.Task):
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(self._report_task)

    @staticmethod
    def _report_task(task):
        if not task.cancelled() and task.exception() is not None:
            logger.error("Session scheduler failed", exc_info=task.exception())

    async def wait_idle(self):
        while self.tasks:
            results = await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException) and not isinstance(
                    result, asyncio.CancelledError
                ):
                    raise result

    async def list_delegations(self, session_id):
        await self.store.get_session(session_id, "operator")
        return await self.delegations.list(session_id)

    async def get_delegation(self, session_id, delegation_id):
        await self.store.get_session(session_id, "operator")
        return await self.delegations.get(session_id, delegation_id)

    async def launch_background(self, session, claim, call, delegation, mcp_bindings, image_ids=()):
        kind = call.arguments["kind"]
        allowed = (
            CODING_TOOLS
            if kind == "coding"
            else {*READ_TOOLS, *(name for name in session.tools if name.startswith("mcp__"))}
        )
        coding_research = kind == "research"
        if coding_research:
            allowed = CODING_RESEARCH_TOOLS
        prompt = session.prompt
        if coding_research:
            prompt += (
                "\nInvestigate the assigned code question using read-only tools. "
                "Return concise findings with paths."
            )
        tools = tuple(sorted(allowed.intersection(session.tools)))
        parent = await self.sessions.policies.get(session.id)
        coding_task = parent["snapshot"].get("coding_task") if parent else None
        snapshot = self.sessions.snapshot(
            tools,
            engine="deep",
            mcp_catalog=mcp_bindings,
            model_id=parent["snapshot"].get("model_id") if parent else None,
            coding_task={**coding_task, "owner": session.id} if coding_task else None,
        )
        handle = await self.delegations.spawn_background(
            claim,
            delegation["id"],
            prompt=prompt,
            tools=tools,
            permission_mode=session.permission_mode,
            snapshot=snapshot,
            task=call.arguments["task"],
            image_ids=image_ids,
        )
        self.schedule(handle["session_id"])
        return handle

    @mutation
    async def steer(self, session_id, submission_id, text):
        """Inject operator guidance into a live session as a follow-up admission.

        Steering never mutates an in-flight model call. The new admission is
        durably queued through the normal path and is consumed at the next safe
        boundary, so it obeys the same snapshot, budget and approval rules.
        """
        session = await self.store.get_session(session_id, "operator")
        await self.sessions.validate(session)
        if not text.strip():
            raise DomainError("input_empty", "Steering text must not be empty")
        admission = await self.store.admit(
            session, principal="operator", submission_id=submission_id, text=text
        )
        self.schedule(session.id)
        return admission

    @mutation
    async def steer_delegation(self, session_id, delegation_id, submission_id, text):
        row = await self.get_delegation(session_id, delegation_id)
        if row["mode"] != "background" or not row["child_session_id"]:
            raise DomainError("delegation_not_background", "Delegation has no background session")
        if row["stop_requested"]:
            raise DomainError("delegation_stopped", "Background delegation has been stopped")
        child = await self.store.get_session(row["child_session_id"], "operator")
        await self.sessions.validate(child)
        admission = await self.store.admit(
            child, principal="operator", submission_id=submission_id, text=text
        )
        if admission.status == "queued":
            await self.delegations.mark_steered(row["id"], admission.id)
        self.schedule(child.id)
        return admission

    @mutation
    async def stop_delegation(self, session_id, delegation_id):
        await self.store.get_session(session_id, "operator")
        row = await self.delegations.request_stop(session_id, delegation_id)
        child_id = row["child_session_id"]
        if child_id:
            status = await self.store.session_status(child_id, "operator")
            for admission in status["active_admissions"]:
                if admission.status == "started":
                    task = self.active.get(admission.id)
                    if task is not None:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                elif admission.status in {"queued", "waiting_approval"}:
                    await self.cancel_pending_admission(child_id, admission.id)
            await self.delegations.reconcile_background()
        return await self.get_delegation(session_id, delegation_id)

    def register_hook(self, event, name, handler) -> None:
        """Register an operator-supplied lifecycle hook at tool/model boundaries."""
        self.hook_bus.register(event, name, handler)

    def rewind(self, admission_id: str) -> list[str]:
        """Restore files captured for an admission to their pre-write bytes."""
        return self.rewind_ledger.rewind(admission_id)

    def rewind_history(self) -> list[dict]:
        return self.rewind_ledger.history()

    async def session_memory(self, session_id: str) -> str:
        """Derive a structured, evidence-only memory of a session."""
        from deep_harness.domain.session_memory import derive_memory

        session = await self.store.get_session(session_id, "operator")
        events = await self.store.event_history(session_id)
        return derive_memory(events, title=session.id).render()

    def runtime(
        self,
        session,
        claim,
        mcp_bindings=None,
        *,
        stage_limits=None,
        job_id=None,
        model_id=None,
        workflow_step=None,
        execution_scope=None,
        coding_task=None,
        binding=None,
    ):
        runtime_type = HarnessRuntime if session.engine == "deep" else StandardRuntime
        snapshot = (binding or {}).get("snapshot") or {}
        projection = snapshot.get("context_projection") or {}
        frozen_settings = projection.get("settings")
        context_settings = (
            ContextSettings.model_validate(frozen_settings)
            if isinstance(frozen_settings, dict)
            else self.context_settings
        )
        kwargs = dict(
            session=session,
            claim=claim,
            scope=execution_scope or self.scope,
            model=self.sessions.select_model(model_id, session.tools),
            store=self.store,
            executions=self.executions,
            receipts=self.receipts,
            saver=self.saver,
            limits=stage_limits or self.limits,
            mcp=self.mcp,
            mcp_bindings=mcp_bindings,
            web_client=self.web,
            artifacts=self.artifacts,
            deliverables=self.markdown_deliveries,
            context_settings=context_settings,
            frozen_tools=snapshot.get("tools"),
            stop_gate_settings=load_stop_gate_settings(),
            job_id=job_id,
        )
        if self.executor is not None:
            kwargs["executor"] = self.executor
        if workflow_step is not None and workflow_step["kind"] != "agent":
            kwargs["model"] = WorkflowModel(workflow_step)
        if runtime_type is HarnessRuntime and stage_limits is None:
            kwargs["background_launcher"] = self.launch_background
        if runtime_type is HarnessRuntime and coding_task and coding_task["verification_command"]:
            kwargs["verification_command"] = coding_task["verification_command"]
        if not (coding_task or {}).get("owner") and stage_limits is None:

            async def pause_requested():
                return self.workspaces.paused(session.id)

            kwargs["pause_probe"] = pause_requested
        if stage_limits is not None:
            kwargs["model_lock"] = self.jobs.model_lock
            kwargs["pause_probe"] = lambda: self.jobs.ledger.paused(job_id)
        if self.models is not None:
            kwargs["model_lock"] = self.models.slots[model_id or self.models.default]
        instance = runtime_type(**kwargs)
        if coding_task and coding_task.get("verification_command"):
            instance.verification_command = coding_task["verification_command"]
        instance.gateway.set_hook_bus(self.hook_bus)
        instance.gateway.rewind_ledger = self.rewind_ledger
        return instance

    async def drain(self, session_id: str):
        async with self.locks.setdefault(session_id, asyncio.Lock()):
            session = await self.store.get_session(session_id, "operator")
            try:
                await self.sessions.validate(session)
            except DomainError as exc:
                logger.warning("Session %s paused: %s", session.id, exc.code)
                return
            while not self.closing:
                status = await self.drain_next(session)
                if status != "completed":
                    return

    async def drain_next(self, session):
        # A claim left in `started` by an interrupted execution would block this
        # session forever, because `started` is in BLOCKING. Recover orphans
        # before every claim attempt, excluding the tasks that are live right
        # now. This complements the one-shot recovery performed at startup.
        recovered = await self.executions.recover_stale_active(
            set(self.active), session_id=session.id
        )
        for row in recovered:
            logger.warning(
                "Recovered orphaned admission %s in session %s as %s",
                row["admission_id"],
                row["session_id"],
                row["status"],
            )
        if self.workspaces.paused(session.id):
            return None
        paused = await self.executions.paused_job_admission(session.id)
        ready = await self.receipts.decided_waiting(session.id) if paused is None else ()
        task_scope = self.scope
        candidate = None
        if paused is None and not ready:
            candidate = await self.executions.queued_candidate(session.id)
            if candidate is None:
                return None
            binding = await self.sessions.policies.get(session.id)
            coding_task = binding["snapshot"].get("coding_task") if binding else None
            if coding_task and coding_task["mode"] != "in_place":
                task_scope = await self.prepare_admission(candidate, coding_task)
                if task_scope is None:
                    return None
        async with self.run_slots or nullcontext():
            if self.closing or self.workspaces.paused(session.id):
                return None
            if paused is not None:
                claim = await self.executions.resume(
                    paused,
                    session.id,
                    self.owner,
                    job_paused=True,
                )
            elif ready:
                pending = ready[0]
                claim = await self.executions.resume(
                    pending["admission_id"],
                    session.id,
                    self.owner,
                    expected_generation=pending["generation"],
                )
            else:
                claim = await self.executions.claim(
                    session.id,
                    self.owner,
                    expected_admission=candidate.id,
                )
            if claim is not None:
                return await self.execute(
                    session,
                    claim,
                    resume=bool(ready) or paused is not None,
                    task_scope=task_scope,
                )

    async def prepare_admission(self, admission, coding_task):
        operation = asyncio.create_task(
            self.workspaces.prepare(
                coding_task.get("owner", admission.session_id),
                coding_task["mode"],
                progress=lambda phase, **detail: self.executions.workspace_phase(
                    admission,
                    phase,
                    **detail,
                ),
            )
        )
        self.preparing[admission.id] = operation
        try:
            return self.workspaces.scope_for(await operation)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return None  # The operator cancelled the still-queued admission.
        except Exception as exc:
            code = exc.code if isinstance(exc, DomainError) else "workspace_unknown"
            if code == "workspace_unknown":
                logger.warning(
                    "Workspace preparation stopped for %s (%s)", admission.id, type(exc).__name__
                )
            status = "unknown" if code == "workspace_unknown" else "interrupted"
            result = f"Workspace preparation stopped [{code}]"
            if await self.executions.finish_workspace_preflight(admission, status, result, code):
                await self.delegations.settle_background(admission.session_id, status, result)
            return None
        finally:
            self.preparing.pop(admission.id, None)

    async def execute(self, session, claim, *, resume=False, task_scope=None):
        self.active[claim.admission.id] = asyncio.current_task()
        clock = asyncio.get_running_loop().time
        started = clock()
        result = None
        try:
            await self.delegations.settle_background(session.id, "running", None)
            binding = await self.sessions.policies.get(session.id)
            mcp_bindings = binding["snapshot"].get("mcp_bindings") if binding else None
            coding_task = binding["snapshot"].get("coding_task") if binding else None
            stage = await self.jobs.ledger.owner(session.id)
            limits = ExecutionSettings.model_validate(stage["limits"]) if stage else self.limits
            spent = await self.executions.active_seconds(claim.admission.id)
            remaining = limits.wall_seconds - spent - (clock() - started)
            if stage is not None:
                deadline = await self.jobs.ledger.deadline(stage["job_id"])
                if deadline is not None:
                    remaining = min(remaining, deadline - time.time())
            if remaining <= 0:
                raise DomainError("budget_exhausted", "Cumulative active execution time exhausted")
            runtime = None
            deadline = asyncio.timeout(remaining)
            try:
                async with deadline:
                    task_scope = task_scope or self.scope
                    if resume and coding_task and coding_task["mode"] != "in_place":
                        task = await finish_io(
                            self.workspaces.open,
                            coding_task.get("owner", session.id),
                            coding_task["mode"],
                        )
                        task_scope = self.workspaces.scope_for(task)
                    runtime = self.runtime(
                        session,
                        claim,
                        mcp_bindings,
                        stage_limits=limits if stage else None,
                        job_id=stage["job_id"] if stage else None,
                        model_id=binding["snapshot"].get("model_id") if binding else None,
                        workflow_step=stage["definition"].get("step") if stage else None,
                        execution_scope=task_scope,
                        coding_task=coding_task,
                        binding=binding,
                    )
                    if session.engine == "deep":
                        runtime.deadline = clock() + remaining
                    result = await runtime.run(resume=resume)
            except TimeoutError:
                if not deadline.expired() or runtime is None or session.engine != "deep":
                    raise
                result = await runtime.partial_coding_result("execution_wall_limit")
        except asyncio.CancelledError:
            stopped = claim.admission.id in self.stopping
            self.stopping.discard(claim.admission.id)
            status, result = "unknown", "Execution cancelled; outcome is unknown"
            if stopped:
                try:
                    unsafe = await self.receipts.has_dispatched_effects(claim)
                except Exception:
                    unsafe = True
                if not unsafe:
                    status, result = "stopped", "本轮任务已停止"
                    try:
                        await self._persist_partial_message(claim)
                    except Exception:
                        logger.warning(
                            "Could not persist partial message for %s", claim.admission.id
                        )
            await self.executions.settle(claim, status, result, elapsed=clock() - started)
            await self.delegations.settle_background(session.id, status, result)
            raise
        except Exception as exc:
            # Persist a useful category, never provider exception text containing credentials.
            category = exc.code if isinstance(exc, DomainError) else type(exc).__name__
            if isinstance(exc, DomainError):
                logger.warning("Execution stopped [%s]", category)
            else:
                logger.error(
                    "Execution stopped admission=%s generation=%s category=%s",
                    claim.admission.id,
                    claim.admission.generation,
                    category,
                )
            status = (
                "interrupted"
                if category
                in {
                    "budget_exhausted",
                    "context_budget_exhausted",
                    "context_integrity_failed",
                    "context_conflict",
                    "stop_gate_open_steps",
                    "verification_failed",
                    "stop_gate_rejected",
                    "harness_output",
                    "empty_model_response",
                    "ollama_response_error",
                    "model_connection_failed",
                    "model_request_failed",
                    "sandbox_state_lost",
                    "workspace_lost",
                    "workspace_busy",
                    "workspace_git",
                    "workspace_incomplete",
                    "artifact_not_found",
                    "image_corrupt",
                }
                else "unknown"
            )
            failure = f"Execution stopped [{category}]"
            if category in {
                "budget_exhausted",
                "ollama_response_error",
                "model_connection_failed",
                "model_request_failed",
            } and isinstance(exc, DomainError):
                failure += f": {exc}"
            if category == "unknown_effect" and isinstance(exc, DomainError):
                failure += f": {exc}"
            if category == "context_budget_exhausted":
                failure += (
                    ": Input, tool schemas or history exceed the context budget. "
                    "Use smaller reads/input or a new session; for Ollama configure "
                    "--context-window (model.context_window_tokens in TOML) within "
                    "the model and memory limits."
                )
            if category == "empty_model_response":
                failure += (
                    ": The model produced tokens but no readable answer. Thinking/"
                    "reasoning output is not supported by this adapter; set "
                    "[model] reasoning = false (the default) or use a non-thinking "
                    "model, then retry in a new session."
                )
            await self.executions.settle(claim, status, failure, elapsed=clock() - started)
            await self.delegations.settle_background(session.id, status, failure)
            return status
        finally:
            self.active.pop(claim.admission.id, None)
            if result is None or result["status"] not in {"waiting_approval", "job_paused"}:
                await self.finish_sandbox(claim.admission.id)
        await self.executions.settle(
            claim,
            result["status"],
            result["result"],
            interactions=result.get("interactions", ()),
            elapsed=clock() - started,
        )
        if stage is not None and result.get("status") == "interrupted" and result.get("handoff"):
            try:
                await self.jobs.ledger.update_attempt(
                    stage["job_id"],
                    stage["position"],
                    stage["attempt"],
                    status="handoff",
                    continuation_reason=(result["handoff"] or {}).get(
                        "reason", "budget_soft_boundary"
                    ),
                    ended_at=time.time(),
                )
            except Exception:
                logger.warning("Could not record handoff attempt for %s", claim.admission.id)
        await self.delegations.settle_background(session.id, result["status"], result["result"])
        if self.artifacts is not None and result["status"] == "completed" and result["result"]:
            try:
                await self.artifacts.result(claim.admission, result["result"])
            except (DomainError, OSError):
                logger.warning("Result artifact was not published for %s", claim.admission.id)
        if result["status"] == "completed" and self.auto_curate:
            self.track(asyncio.create_task(self._curate_completed(session.id)))
        return result["status"]

    async def finish_sandbox(self, run_id):
        if self.executor is not None:
            try:
                await self.executor.finish(run_id)
            except (OSError, TimeoutError):
                logger.warning("Could not confirm sandbox cleanup for %s", run_id)

    async def _curate_completed(self, session_id):
        try:
            async with self.locks.setdefault(session_id, asyncio.Lock()):
                await self.store.get_session(session_id, "operator")
                await self.curator.propose(session_id)
        # Isolate optional curator failures; provider exception text may contain secrets.
        except Exception as exc:  # health: allow BLE001 -- log only the exception class
            logger.warning("Automatic curation for %s failed: %s", session_id, type(exc).__name__)

    @mutation
    async def approve(
        self,
        session_id: str,
        interaction_id: str,
        generation: int,
        decision: str,
    ):
        if decision not in {"approve", "deny"}:
            raise DomainError("invalid_decision", "Decision must be approve or deny")
        async with self.locks.setdefault(session_id, asyncio.Lock()):
            session = await self.store.get_session(session_id, "operator")
            await self.sessions.validate(session)
            admission_id = await self.receipts.decide(
                interaction_id,
                session_id,
                generation,
                decision,
            )
            self.schedule(session_id)
        return admission_id

    @mutation
    async def set_permissions(
        self, session_id, mode, expected_revision, full_access_acknowledged=False
    ):
        if self.scope.server_mode and mode != "ask":
            raise DomainError("permission_mode", "The server uses explicit approval")
        if await self.jobs.ledger.owner(session_id) is not None:
            raise DomainError("job_stage_managed", "Permissions are fixed for job stages")
        status = await self.store.session_status(session_id, "operator")
        if status["active_admissions"]:
            raise DomainError("permissions_busy", "Finish pending work before changing permissions")
        if mode == "full" and not full_access_acknowledged:
            raise DomainError(
                "full_access_acknowledgement_required",
                "Full access requires an explicit risk acknowledgement",
            )
        async with self.locks.setdefault(session_id, asyncio.Lock()):
            return await change_permissions(self.store, session_id, mode, expected_revision)

    @mutation
    async def revoke_reuse(self, session_id, admission_id):
        await self.store.get_session(session_id, "operator")
        admission = await self.store.get_admission(admission_id, session_id)
        await self.receipts.revoke_reuse(session_id, admission.id)
        return await self.sessions.status(session_id)

    @mutation
    async def task_control(self, session_id, action=None):
        session = await self.store.get_session(session_id, "operator")
        binding = await self.sessions.policies.get(session.id)
        task = binding["snapshot"].get("coding_task") if binding else None
        if (task or {}).get("owner") or await self.jobs.ledger.owner(session_id) is not None:
            raise DomainError("task_not_found", "Use the owning task to pause this session")
        if action == "stop":
            return await self.stop_session(session.id)
        if action is not None:
            async with self.control:
                self.workspaces.set_pause(session.id, action == "pause")
            if action == "resume":
                self.schedule(session.id)
        return {"pause_requested": self.workspaces.paused(session.id)}

    async def _persist_partial_message(self, claim):
        """Persist unfinished stream text as a marked partial assistant message.

        Streamed ``model.delta`` events are durable but provisional; the final
        assistant message is only committed once the model call completes. When
        a run is stopped mid-stream there is no committed message, so the next
        turn would not see what the model already said. This rebuilds that text
        from the deltas and writes it as a ``host_generated`` partial message.

        Tool calls are not reconstructed: they arrive in the stream ``result``,
        not in text deltas, so a half-written tool call can never be captured
        here. A message that was already committed is left untouched.
        """
        events = await self.store.event_history(
            claim.admission.session_id, run_id=claim.admission.id
        )
        deltas_by_message: dict[str, list[tuple[int, str]]] = {}
        for event in events:
            if event.get("type") != "model.delta":
                continue
            payload = event.get("payload") or {}
            message_id = payload.get("message_id")
            text = payload.get("text")
            if not isinstance(message_id, str) or not isinstance(text, str) or not text:
                continue
            deltas_by_message.setdefault(message_id, []).append(
                (int(event.get("seq") or 0), text)
            )
        if not deltas_by_message:
            return
        committed = {
            message.get("id") for message in await self.store.history(claim.admission.session_id)
        }
        for message_id, parts in deltas_by_message.items():
            if message_id in committed:
                continue
            partial_id = f"{message_id}:partial"
            if partial_id in committed:
                continue
            content = "".join(text for _, text in sorted(parts)).strip()
            if not content:
                continue
            payload = {
                "id": partial_id,
                "role": "assistant",
                "content": content + "\n\n[本轮已停止，回复未完成]",
                "host_generated": True,
                "partial": True,
            }
            async with self.store.transaction() as conn:
                await self.store.append_message(conn, claim, payload)

    @mutation
    async def stop_session(self, session_id):
        """Stop the current turn like WorkBuddy: terminate in-flight work, keep
        committed output, and leave the session free for the next message.

        ``stopped`` is deliberately not a blocking state, so a follow-up
        ``submit()`` is scheduled normally. An outstanding dispatched effect is
        settled as ``unknown`` at the CancelledError boundary and still requires
        reconciliation; stop never retries or resumes it.
        """
        session = await self.store.get_session(session_id, "operator")
        async with self.control:
            self.workspaces.set_pause(session.id, False)
        status = await self.store.session_status(session_id, "operator")
        for admission in status["active_admissions"]:
            admission_id = admission.id
            if admission.status == "started":
                self.stopping.add(admission_id)
                task = self.active.get(admission_id)
                if task is not None:
                    task.cancel()
                    await asyncio.wait(
                        {task}, timeout=number("lifecycle.cancel_wait_seconds")
                    )
                else:
                    # No live task owns this claim; recover it so the operator
                    # is not permanently blocked by a stranded "started" row.
                    self.stopping.discard(admission_id)
                    await self.executions.recover_stale_active(
                        set(self.active), session_id=session_id
                    )
            elif admission.status in {"queued", "waiting_approval", "job_paused"}:
                await self.cancel_pending_admission(
                    session_id, admission_id, terminal="stopped"
                )
                await self.finish_sandbox(admission_id)
        # Stop background child sessions spawned by this session.
        for delegation in await self.delegations.list(session_id):
            child = delegation.get("child_session_id")
            if not child or delegation.get("stop_requested"):
                continue
            child_status = await self.store.session_status(child, "operator")
            for child_admission in child_status["active_admissions"]:
                if child_admission.status == "started":
                    child_task = self.active.get(child_admission.id)
                    if child_task is not None:
                        self.stopping.add(child_admission.id)
                        child_task.cancel()
                        await asyncio.wait(
                            {child_task}, timeout=number("lifecycle.cancel_wait_seconds")
                        )
                elif child_admission.status in {"queued", "waiting_approval"}:
                    await self.cancel_pending_admission(
                        child, child_admission.id, terminal="stopped"
                    )
            await self.delegations.request_stop(session_id, delegation["id"])
        # No schedule(): a stopped turn must not run the next queued admission.
        settled = await self.store.session_status(session_id, "operator")
        return {
            "stop_requested": False,
            "latest_status": settled["latest_admission"].status
            if settled["latest_admission"] else None,
        }

    @mutation
    async def development_processes(
        self,
        session_id,
        *,
        start=None,
        stop=None,
    ):
        async with self.locks.setdefault(session_id, asyncio.Lock()):
            session = await self.store.get_session(session_id, "operator")
            binding = await self.sessions.policies.get(session.id)
            task = binding["snapshot"].get("coding_task") if binding else None
            if session.engine != "deep" or not task or task.get("owner"):
                raise DomainError("process_denied", "This session does not own a task workspace")
            if self.scope.server_mode and (
                not self.executor or task["mode"] != "copy" or TERMINAL_TOOL not in session.tools
            ):
                raise DomainError("process_denied", "Web processes require sandbox command access")
            home = self.workspaces.home(session_id) / "processes"
            if stop is not None:
                return await self.development.stop(home, stop)
            if start is None:
                return await asyncio.to_thread(self.development.list, home)
            workspace = await self.workspaces.prepare(session_id, task["mode"])
            async with workspace_lease(workspace.root):
                return await self.development.start(
                    home, workspace.root, **start, executor=self.executor
                )

    @mutation
    async def deliver(self, session_id, action=None, revision=None, change_set_id=None):
        if self.scope.server_mode and action != "export":
            raise DomainError("delivery_denied", "Server workspaces cannot write back to the host")
        async with self.locks.setdefault(session_id, asyncio.Lock()):
            session = await self.store.get_session(session_id, "operator")
            binding = await self.sessions.policies.get(session.id)
            task = binding["snapshot"].get("coding_task") if binding else None
            if (
                not task
                or task["mode"] == "in_place"
                or not (self.workspaces.home(session.id) / "workspace.json").exists()
            ):
                raise DomainError("delivery_not_found", "This session has no isolated workspace")
            allow_discarded = action in {None, "undo", "reconcile"}
            workspace = await finish_io(
                self.workspaces.open, session.id, task["mode"], allow_discarded
            )
            delivery = TaskDelivery(self.workspaces, workspace)
            async with workspace_lease(workspace.root):
                status = await self.store.session_status(session.id, "operator")
                latest = status["latest_admission"]
                verification = None
                if latest and latest.status == "completed" and latest.result:
                    try:
                        verification = json.loads(latest.result)["execution_evidence"][
                            "verification"
                        ]["receipt"]
                    except (KeyError, TypeError, ValueError):
                        pass
                bundles = BundleStore(delivery.home / "changesets")
                if action is None:
                    return await finish_io(delivery.preview, bundles, verification)
                if status["active_admissions"]:
                    raise DomainError("delivery_conflict", "Resolve unfinished task activity first")
                if action == "export":
                    identifier, raw = await finish_io(delivery.freeze, verification)
                    await finish_io(bundles.save, raw)
                    return identifier, raw
                processes = await asyncio.to_thread(
                    self.development.list, self.workspaces.home(session_id) / "processes"
                )
                if any(row["status"] in {"running", "unknown"} for row in processes):
                    raise DomainError("delivery_conflict", "Resolve development processes first")
                async with workspace_lease(workspace.source):
                    try:
                        bundle = (
                            await finish_io(bundles.get, change_set_id) if change_set_id else None
                        )
                        return await dispatch_delivery(
                            self.saver, session.id, delivery, action, revision, bundle
                        )
                    except OSError as exc:
                        raise DomainError(
                            "delivery_conflict", "A delivery file is inaccessible"
                        ) from exc

    @mutation
    async def imported_bundle(self, *, raw=None, identifier=None, action=None):
        if self.scope.server_mode:
            raise DomainError("delivery_denied", "Web packages are applied from a local project")
        store = BundleStore(self.scope.home / "imports")
        async with workspace_lease(self.scope.workspace):
            bundle = (
                await finish_io(store.save, raw)
                if raw is not None
                else await finish_io(store.get, identifier)
            )
            delivery = ImportedDelivery(self.workspaces, store, bundle)
            if action is None:
                return await finish_io(delivery.preview)
            try:
                return await dispatch_delivery(
                    self.saver,
                    bundle["id"],
                    delivery,
                    action,
                    bundle["manifest"]["revision"],
                )
            except OSError as exc:
                raise DomainError("delivery_conflict", "An imported path is inaccessible") from exc

    @mutation
    async def change_session_metadata(self, session_id, revision, changes):
        return await self.session_management.change(session_id, revision, changes)

    @mutation
    async def delete_session(self, session_id):
        return await self.session_deletion.start(session_id)

    @mutation
    async def fork_session(self, session_id, request_id):
        async with self.locks.setdefault(session_id, asyncio.Lock()):
            session = await self.store.get_session(session_id, "operator")
            bound = await self.sessions.policies.get(session_id)
            knowledge = bound["snapshot"].get("knowledge") if bound else None
            catalog = await self.sessions.catalog_for(session.tools)
            return await self.sessions.branches.fork(
                session,
                request_id,
                self.sessions.snapshot(
                    session.tools,
                    engine=session.engine,
                    knowledge=knowledge,
                    mcp_catalog=catalog,
                    model_id=bound["snapshot"].get("model_id") if bound else None,
                    coding_task=bound["snapshot"].get("coding_task") if bound else None,
                ),
            )

    @mutation
    async def cancel(self, session_id, admission_id):
        await self.store.get_session(session_id, "operator")
        admission = await self.store.get_admission(admission_id, session_id)
        task = self.active.get(admission_id)
        if admission.status == "started" and task is not None:
            task.cancel()
            await asyncio.wait({task}, timeout=number("lifecycle.cancel_wait_seconds"))
            return await self.store.get_admission(admission_id, session_id)
        if admission.status == "started":
            # Orphaned claim: no live task owns it, so cancel_pending would
            # reject it as "execution_busy". Recover first so the operator can
            # clear the stranded input instead of being permanently blocked.
            await self.executions.recover_stale_active(set(self.active), session_id=session_id)
            admission = await self.store.get_admission(admission_id, session_id)
        result = await self.cancel_pending_admission(session_id, admission_id)
        await self.finish_sandbox(admission_id)
        if result.status == "cancelled":
            self.schedule(session_id)
        return result

    async def cancel_pending_admission(self, session_id, admission_id, *, terminal=None):
        result = await self.executions.cancel_pending(
            session_id, admission_id, terminal=terminal
        )
        preparing = self.preparing.get(admission_id)
        if result.status == "cancelled" and preparing is not None:
            preparing.cancel()
            await asyncio.wait({preparing}, timeout=number("lifecycle.cancel_wait_seconds"))
        return result

    @mutation
    async def retry_workspace(self, session_id, admission_id):
        await self.store.get_session(session_id, "operator")
        await self.executions.retry_workspace(session_id, admission_id)
        self.schedule(session_id)
        return await self.store.get_admission(admission_id, session_id)

    @mutation
    async def retry_summary(self, session_id, admission_id):
        async with self.locks.setdefault(session_id, asyncio.Lock()):
            session = await self.store.get_session(session_id, "operator")
            admission = await self.store.get_admission(admission_id, session_id)
            if (
                session.engine != "deep"
                or admission.status != "interrupted"
                or not (admission.result or "").startswith(
                    (
                        "部分结果 [coding_finalization]",
                        "部分结果 [coding_finalization_timeout]",
                        "部分结果 [coding_finalization_tool_request]",
                        "部分结果 [budget_exhausted]",
                    )
                )
            ):
                raise DomainError("summary_retry_denied", "No safe summary-only retry is available")
            if await self.jobs.ledger.owner(session_id):
                raise DomainError("summary_retry_denied", "Resume this input from the job controls")
            history = await self.store.history(session_id, admission_id=admission_id)
            files, commands, _ = coding_evidence(history)
            if not (reading_evidence(history) or files or commands):
                raise DomainError("summary_retry_denied", "No confirmed evidence can be summarized")
            await self.sessions.validate(session)
            binding = await self.sessions.policies.get(session_id)
            snapshot = binding["snapshot"] if binding else {}
            claim = await self.executions.claim_summary_retry(admission, self.owner)
            task = asyncio.create_task(self.run_summary_retry(session, claim, snapshot))
            self.active[admission_id] = task
            self.track(task)
            return claim.admission

    async def run_summary_retry(self, session, claim, snapshot):
        clock = asyncio.get_running_loop().time
        started = clock()
        try:
            async with self.locks.setdefault(session.id, asyncio.Lock()):
                async with self.run_slots or nullcontext():
                    runtime = self.runtime(
                        session,
                        claim,
                        snapshot.get("mcp_bindings"),
                        model_id=snapshot.get("model_id"),
                        coding_task=snapshot.get("coding_task"),
                    )
                    result = await runtime.retry_summary()
                await self.executions.settle(
                    claim,
                    result["status"],
                    result["result"],
                    elapsed=clock() - started,
                )
                if result["status"] == "completed":
                    self.schedule(session.id)
        except asyncio.CancelledError:
            await self.executions.settle(
                claim,
                "interrupted",
                claim.admission.result,
                elapsed=clock() - started,
            )
            raise
        except Exception as exc:
            logger.warning("Summary retry stopped [%s]", type(exc).__name__)
            await self.executions.settle(
                claim,
                "interrupted",
                claim.admission.result,
                elapsed=clock() - started,
            )
        finally:
            self.active.pop(claim.admission.id, None)

    @mutation
    async def backup(self, destination):
        async with self.control:
            if self.maintenance:
                raise DomainError("maintenance", "A profile backup is in progress")
            self.maintenance = True
            others = self.mutations - {asyncio.current_task()}
        try:
            if others:
                _, pending = await asyncio.wait(
                    others, timeout=number("lifecycle.backup_mutation_drain_seconds")
                )
                if pending:
                    raise DomainError(
                        "maintenance_busy", "Profile mutations did not finish in time"
                    )
            clock = asyncio.get_running_loop().time
            deadline = clock() + number("lifecycle.backup_execution_drain_seconds")
            while running := {task for task in self.tasks if not task.done()}:
                _, pending = await asyncio.wait(running, timeout=max(0, deadline - clock()))
                if pending:
                    raise DomainError("maintenance_busy", "Profile execution did not drain in time")
            if await self.session_management.cleanup_queue():
                raise DomainError("maintenance_busy", "Finish pending session cleanup first")
            archive = asyncio.create_task(
                asyncio.to_thread(create_archive, self.scope, destination)
            )
            try:
                return await asyncio.shield(archive)
            except asyncio.CancelledError:
                await archive
                raise
        finally:
            self.maintenance = False

    @mutation
    async def reconcile(self, session_id, admission_id, generation, evidence, effects):
        await self.store.get_session(session_id, "operator")
        await reconcile(self.store, session_id, admission_id, generation, evidence, effects)
        return await self.sessions.status(session_id)

    async def trace(self, session_id, admission_id):
        """Return a read-only derived trace for one admission.

        Telemetry is diagnostic: it never mutates execution state. Callers must
        own the session (project scope already enforces profile isolation).
        """
        trace = await self.telemetry.trace(session_id, admission_id)
        return trace.as_dict()

    async def install_skill(self, document):
        parsed = parse_standard_skill(document)
        # allowed-tools must be real, known tools; a session still narrows them
        # further through its frozen grants.
        unknown = set(parsed.allowed_tools) - set(TOOL_ARGUMENTS)
        if unknown:
            raise DomainError(
                "skill_tool_binding",
                "Skill declares unknown tools: " + ", ".join(sorted(unknown)),
            )
        return await self.knowledge.add_skill(document)

    @mutation
    async def disable_skill(self, name):
        await self.knowledge.disable_skill(name)

    @mutation
    async def add_memory(self, content, source="operator"):
        return await self.knowledge.remember(content, source)

    @mutation
    async def forget_memory(self, memory_id):
        await self.knowledge.forget(memory_id)

    @mutation
    async def curate(self, session_id):
        await self.store.get_session(session_id, "operator")
        return await self.curator.propose(session_id)

    @mutation
    async def decide_memory_candidate(self, candidate_id, decision):
        return await self.curator.ledger.decide(candidate_id, decision)


class ProjectHost:
    def __init__(
        self,
        state_dir: Path,
        workspace: Path,
        model_factory=None,
        *,
        recover_queued=True,
        execution_limits=None,
        mcp_objects=None,
        web_settings=None,
        web_clients=None,
        models=None,
        run_slots=None,
        server_mode=None,
        protected_paths=(),
        connectors=None,
        executor=None,
        upload_limit=None,
        telemetry_settings=None,
        context_settings=None,
    ):
        self.profiles = ProfileResolver(state_dir, workspace)
        self.telemetry_settings = telemetry_settings
        self.context_settings = context_settings
        self.model_factory = model_factory or (lambda scope: DiagnosticModel())
        self.recover_queued = recover_queued
        self.execution_limits = execution_limits
        self.mcp_objects = mcp_objects or {}
        self.web_settings = web_settings
        self.web_clients = web_clients or {}
        self.models = models
        self.run_slots = run_slots
        self.server_mode = server_mode
        self.protected_paths = protected_paths
        self.connectors = connectors
        self.executor = executor
        self.upload_limit = upload_limit
        self.apps: dict[str, ProfileApplication] = {}
        self.lock = asyncio.Lock()

    async def application(self, profile_id: str) -> ProfileApplication:
        async with self.lock:
            if profile_id not in self.apps:
                scope = replace(
                    self.profiles.resolve(profile_id),
                    server_mode=self.server_mode,
                    protected_paths=self.protected_paths,
                    executor_revision=fingerprint(
                        {
                            "image": self.executor.image_id,
                            "settings": self.executor.settings.model_dump(),
                        }
                    )
                    if self.executor is not None
                    else None,
                )
                self.apps[profile_id] = await ProfileApplication(
                    scope,
                    self.model_factory(scope),
                    recover_queued=self.recover_queued,
                    execution_limits=self.execution_limits,
                    mcp_objects=self.mcp_objects.get(profile_id),
                    web_settings=self.web_settings,
                    web_client=self.web_clients.get(profile_id),
                    models=self.models,
                    run_slots=self.run_slots,
                    connectors=self.connectors,
                    executor=self.executor,
                    upload_limit=self.upload_limit,
                    telemetry_settings=self.telemetry_settings,
                    context_settings=self.context_settings,
                ).start()
            return self.apps[profile_id]

    async def close(self, grace_seconds=SHUTDOWN_GRACE_SECONDS):
        for app in self.apps.values():
            await app.close(grace_seconds=grace_seconds)
        self.apps.clear()

    async def restore(self, profile_id, source):
        scope = self.profiles.resolve(profile_id)
        lease = await acquire_lease(scope)
        try:
            return await asyncio.to_thread(restore_archive, scope, source)
        finally:
            lease.release()
