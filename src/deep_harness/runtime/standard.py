"""A single explicit LangGraph loop using project-owned receipts and approvals."""

from contextlib import nullcontext
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError

from deep_harness.application.config import (
    load_context_settings,
    load_stop_gate_settings,
)
from deep_harness.application.project_instructions import with_project_instructions
from deep_harness.application.shell import resolve_shell_contract
from deep_harness.application.tools import ToolGateway, tool_definitions
from deep_harness.domain.context_policy import ContextPolicy
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError, ToolCall
from deep_harness.domain.shell_contract import TERMINAL_TOOL, terminal_guidance
from deep_harness.infrastructure.branches import BranchLedger
from deep_harness.runtime.approval_checkpoint import (
    interrupt_outcome,
    pause_at_boundary,
    resume_command,
)
from deep_harness.runtime.context import ContextProjector, record_projection
from deep_harness.runtime.continuation import ContinuationController
from deep_harness.runtime.images import user_message
from deep_harness.runtime.inference import Inference, last_call_tokens, usage_totals
from deep_harness.runtime.loops import detect_loops
from deep_harness.runtime.state import RuntimeState
from deep_harness.runtime.stop_gate import StopGate
from deep_harness.server_config import number, setting


def append_unique(current: list[dict], incoming: list[dict]) -> list[dict]:
    """Only append stable IDs. A replay cannot rewrite an existing message."""
    result = list(current)
    known = {message["id"]: message for message in current}
    for message in incoming:
        existing = known.get(message["id"])
        if existing is not None and fingerprint(existing) != fingerprint(message):
            raise DomainError("message_conflict", "Graph replay changed committed content")
        if existing is None:
            result.append(message)
            known[message["id"]] = message
    return result


class State(TypedDict):
    messages: Annotated[list[dict], append_unique]
    admission_id: str
    step: int
    tool_count: int
    finalizing: bool


class StandardRuntime:
    def __init__(
        self,
        *,
        session,
        claim,
        scope,
        model,
        store,
        executions,
        receipts,
        saver,
        limits,
        mcp=None,
        mcp_bindings=None,
        web_client=None,
        model_lock=None,
        pause_probe=None,
        executor=None,
        artifacts=None,
        deliverables=None,
        context_settings=None,
        frozen_tools=None,
        stop_gate_settings=None,
        continuation_settings=None,
        job_id=None,
    ):
        self.session = session
        self.claim = claim
        self.model = model
        self.store = store
        self.artifacts = artifacts
        self.executions = executions
        self.receipts = receipts
        self.limits = limits
        self.model_lock = model_lock
        self.pause_probe = pause_probe
        self.runtime_state = RuntimeState()
        self.policy = ContextPolicy.from_settings(context_settings or load_context_settings())
        self.shell_contract = resolve_shell_contract(scope)
        if frozen_tools is not None:
            self.tool_specs = list(frozen_tools)
        else:
            self.tool_specs = tool_definitions(
                session.tools, mcp_bindings, shell_contract=self.shell_contract
            )
        if hasattr(model, "with_tool_specs"):
            self.model = model.with_tool_specs(self.tool_specs)
        self.context = ContextProjector(
            store,
            executions,
            limits,
            policy=self.policy,
            model=self.model,
            session=session,
        )
        self.stop_gate_settings = stop_gate_settings or load_stop_gate_settings()
        self.stop_gate = StopGate(self.stop_gate_settings)
        self.continuation = ContinuationController(continuation_settings)
        self.job_id = job_id
        self.delegation_id = None
        self.verification_command = None
        self.gateway = ToolGateway(
            scope,
            session,
            receipts,
            claim,
            mcp=mcp,
            mcp_bindings=mcp_bindings,
            web_client=web_client,
            executor=executor,
            deliverables=deliverables,
            artifacts=artifacts,
            shell_contract=self.shell_contract,
        )
        self.system_prompt = with_project_instructions(
            self.session.prompt, self.gateway.scope.workspace, self.gateway.path
        )
        if TERMINAL_TOOL in session.tools:
            guidance = terminal_guidance(self.shell_contract)
            if guidance not in self.system_prompt:
                self.system_prompt = f"{self.system_prompt}\n\n{guidance}"
        graph = StateGraph(State)
        graph.add_node("model", self._model)
        graph.add_node("tools", self._tools)
        graph.add_edge(START, "model")
        graph.add_conditional_edges("model", self._next)
        graph.add_edge("tools", "model")
        self.graph = graph.compile(checkpointer=saver)
        self.config = {
            "configurable": {"thread_id": session.id},
            "recursion_limit": 2 * limits.max_model_calls + 4,
        }

    def _should_finalize(self, state: State, totals: dict, reserve: int = 0) -> bool:
        """Decide whether to stop exploring and produce a bounded final answer.

        The decision and its reason live on the explicit RuntimeState so the
        finalization path is auditable rather than a bare boolean in graph state.
        """
        if not bool(setting("finalization.enabled")) or state.get("finalizing"):
            return False
        if not totals.get("model_calls"):
            return False
        ratio = float(number("finalization.budget_ratio"))
        token_limit = self.limits.max_run_tokens
        reason = None
        if token_limit > 0 and totals["total_tokens"] >= token_limit * ratio:
            reason = "budget_ratio"
        elif token_limit > 0 and totals["total_tokens"] + int(reserve) >= token_limit:
            # Reserve the next call's measured cost before issuing it, so the
            # bounded finalization runs while the answer can still be produced.
            reason = "budget_reserve"
        elif totals["model_calls"] >= self.limits.max_model_calls - 1:
            reason = "model_call_limit"
        elif bool(setting("loops.enabled")):
            signal = detect_loops(
                state["messages"],
                repeated_threshold=int(number("loops.repeated_batch_threshold")),
                oscillation_threshold=int(number("loops.path_oscillation_threshold")),
                repeated_read_threshold=int(number("loops.repeated_read_threshold")),
                repeated_search_threshold=int(number("loops.repeated_search_threshold")),
                no_new_info_threshold=int(number("loops.no_new_info_threshold")),
                no_progress_threshold=int(number("loops.no_progress_threshold")),
            )
            if signal is not None:
                reason = f"loop:{signal.kind}"
        if reason is None:
            return False
        self.runtime_state.mark_finalizing(reason)
        self.runtime_state.step = state["step"]
        self.runtime_state.tool_count = state.get("tool_count", 0)
        return True

    async def _finalize(self, state: State, key: str) -> dict:
        """One bounded, tool-free model call that summarizes gathered evidence."""
        final_messages = [
            *state["messages"],
            {
                "id": f"{self.claim.admission.id}:finalize-note",
                "role": "user",
                "content": (
                    "Stop exploring now. Tools are unavailable for this final turn. "
                    "Answer using only evidence already gathered, cite path:line where known, "
                    "and explicitly note anything you could not confirm. "
                    "Reply in the user's language."
                ),
            },
        ]
        from types import SimpleNamespace

        runtime = SimpleNamespace(
            store=self.store,
            session=SimpleNamespace(id=self.session.id, prompt=self.system_prompt, tools=()),
            claim=self.claim,
            model=self.model,
            artifacts=self.artifacts,
            executions=self.executions,
            limits=self.limits,
            system_prompt=self.system_prompt,
        )
        response = await Inference(runtime).invoke(
            f"{key}:final", final_messages, enforce_budget=False
        )
        response = {
            **response,
            "id": f"{key}:final",
            "role": "assistant",
            "content": response.get("content", ""),
        }
        return {"messages": [response], "step": state["step"] + 1, "finalizing": True}

    async def _model(self, state: State) -> dict:
        await pause_at_boundary(self.pause_probe, self.claim.admission.generation)
        if state["step"] >= self.limits.max_model_calls:
            raise DomainError("budget_exhausted", "Model call limit reached")
        key = f"{state['admission_id']}:model:{state['step']}"
        early_totals = await usage_totals(self.store, self.session.id, self.claim.admission.id)
        reserve = (
            await last_call_tokens(self.store, self.session.id, self.claim.admission.id)
            if self.limits.max_run_tokens > 0 else 0
        )
        if self._should_finalize(state, early_totals, reserve):
            return await self._finalize(state, key)
        handoff = await self.continuation.check(
            self, totals=early_totals, messages=state["messages"]
        )
        if handoff is not None:
            text = await self.continuation.handoff_message(self, handoff)
            message = {
                "id": f"{key}:handoff",
                "role": "assistant",
                "content": text,
                "host_generated": True,
                "handoff": handoff,
            }
            return {"messages": [message], "step": state["step"] + 1}
        projected = await self.context.project_context(
            self.claim,
            self.system_prompt,
            self.tool_specs,
            state["messages"],
            max_context_bytes=getattr(self.model, "context_budget_bytes", None),
        )
        await record_projection(
            self.store, self.executions, self.runtime_state, self.claim, projected
        )
        digest = projected.digest
        response = await self.receipts.model_result(key, digest)
        if response is None:
            async with self.store.transaction() as conn:
                await self.executions.assert_claim(conn, self.claim)
            async with self.model_lock or nullcontext():
                response = await Inference(self).invoke(key, projected.messages)
            response = {**response, "id": key, "role": response.get("role", "assistant")}
            await self.receipts.save_model(self.claim, key, digest, response)
        totals = await usage_totals(self.store, self.session.id, self.claim.admission.id)
        # A tool-free answer is final: its tokens are already spent, so refusing
        # it after the fact would only discard a usable answer. Keep the ceiling
        # for responses that still want another tool round.
        if (
            self.limits.max_run_tokens > 0
            and totals["total_tokens"] > self.limits.max_run_tokens
            and response.get("tool_calls")
        ):
            raise DomainError("budget_exhausted", "Per-run token budget exceeded by model output")
        if not response.get("tool_calls"):
            gate = await self.stop_gate.evaluate(
                self, [*state["messages"], response], answer=response.get("content")
            )
            if not gate.ok:
                self.runtime_state.stop_gate_rejections += 1
                count = self.runtime_state.stop_gate_rejections
                if count > self.stop_gate_settings.max_rejections:
                    raise DomainError(
                        gate.reason or "stop_gate_rejected",
                        "Stop Gate rejected completion: " + (gate.feedback or gate.reason),
                    )
                feedback = {
                    "id": f"stop-gate:{self.claim.admission.id}:{count}",
                    "role": "user",
                    "content": gate.feedback,
                    "host_generated": True,
                    "kind": "stop_gate_feedback",
                }
                async with self.store.transaction() as conn:
                    await self.executions.assert_claim(conn, self.claim)
                    await self.store.append_message(conn, self.claim, feedback)
                return {
                    "messages": [response, feedback],
                    "step": state["step"] + 1,
                }
        return {"messages": [response], "step": state["step"] + 1}

    def runtime_snapshot(self) -> dict:
        """Expose the explicit runtime state for audit and tests."""
        return self.runtime_state.as_dict()

    def _next(self, state: State):
        if state.get("finalizing"):
            return END
        return "tools" if state["messages"][-1].get("tool_calls") else END

    async def _approval(self, call: ToolCall) -> bool:
        key = f"{self.claim.admission.id}:{call.id}"
        digest = fingerprint({"name": call.name, "arguments": call.arguments})
        scope_key, _, can_reuse = self.gateway.approval_scope(call)
        if can_reuse and await self.receipts.scope_granted(
            self.claim, scope_key, self.session.permission_revision, exclude_key=key
        ):
            return True
        proposal = {"tool_name": call.name, "arguments": call.arguments}
        proposal.update(
            reason=self.gateway.approval_reason(call),
            permission_mode=self.session.permission_mode,
            permission_revision=self.session.permission_revision,
            scope_key=scope_key,
            reusable=can_reuse,
        )
        # An interrupt resume replays this node from the beginning. Keep waiting for
        # the durable decision instead of turning a still-pending approval into a
        # permanent "Tool refused" tool result: on the next resume the same tool call
        # would then produce different content and trip message_conflict.
        for _ in range(number("execution.approval_replay_limit")):
            decision = await self.gateway.interaction(call, key, digest, proposal)
            if decision is not None:
                return decision == "approve"
            interrupt(
                {
                    "id": key,
                    "tool_name": call.name,
                    "arguments": call.arguments,
                    "proposal_hash": digest,
                    "generation": self.claim.admission.generation,
                }
            )
            # Only the durable decision is authoritative; a raw resume payload is not.
        raise DomainError("approval_missing", "No durable approval decision exists")

    async def _tools(self, state: State) -> dict:
        results = []
        count = state.get("tool_count", 0)
        await self.executions.reserve_tools(
            self.claim,
            (raw["id"] for raw in state["messages"][-1]["tool_calls"]),
            self.limits.max_tool_calls,
        )
        for raw in state["messages"][-1]["tool_calls"]:
            await pause_at_boundary(self.pause_probe, self.claim.admission.generation)
            call = ToolCall(raw["id"], raw["name"], raw["args"])
            message_id = f"{self.claim.admission.id}:tool:{call.id}"
            # An approval resume replays this node from the start. Reuse the committed
            # result so no tool (especially a write) runs twice and a replay cannot
            # change a message that is already durable.
            committed = await self.store.committed_message(message_id)
            if committed is not None:
                results.append(committed)
                continue
            try:
                self.gateway.validate(call)
                await self.gateway.check_repeated_command(call)
                approval_required = self.gateway.approval_reason(call) is not None
                approved = not approval_required or await self._approval(call)
                content = "Tool denied by user."
                if approved:
                    try:
                        content = await self.gateway.execute(call)
                    except DomainError as exc:
                        if exc.code != "approval_missing":
                            raise
                        if await self._approval(call):
                            content = await self.gateway.execute(call)
            except (ValidationError, OSError, UnicodeError) as exc:
                content = f"Tool error: {type(exc).__name__}: {exc}"
            except DomainError as exc:
                if exc.code in {
                    "unknown_effect",
                    "lease_lost",
                    "effect_conflict",
                    "approval_missing",
                    "sandbox_state_lost",
                }:
                    raise
                content = f"Tool refused [{exc.code}]: {exc}"
            message = {
                "id": message_id,
                "role": "tool",
                "tool_call_id": call.id,
                "content": content,
            }
            async with self.store.transaction() as conn:
                await self.executions.assert_claim(conn, self.claim)
                await self.store.append_message(conn, self.claim, message)
            results.append(message)
        return {"messages": results, "tool_count": count + len(results)}

    async def run(self, *, resume: bool = False) -> dict:
        if resume:
            value = resume_command(await self.graph.aget_state(self.config))
        else:
            checkpoint = await self.graph.aget_state(self.config)
            inherited = (
                [] if checkpoint.values else await BranchLedger(self.store).seed(self.session.id)
            )
            value = {
                "messages": [
                    *inherited,
                    await user_message(self),
                ],
                "admission_id": self.claim.admission.id,
                "step": 0,
                "tool_count": 0,
                "finalizing": False,
            }
        result = await self.graph.ainvoke(value, config=self.config, durability="sync")
        if result.get("__interrupt__"):
            return interrupt_outcome(result["__interrupt__"], self.claim.admission.generation)
        last = result["messages"][-1]
        if isinstance(last, dict) and last.get("handoff"):
            handoff = last["handoff"]
            try:
                async with self.store.transaction() as conn:
                    await self.executions.assert_claim(conn, self.claim)
                    await self.store.append_event(
                        conn,
                        self.session.id,
                        "run.handoff",
                        {
                            "task_id": handoff.get("task_id"),
                            "job_id": handoff.get("job_id"),
                            "attempt": handoff.get("attempt"),
                            "reason": handoff.get("reason", "budget_soft_boundary"),
                            "next_step": handoff.get("next_step", ""),
                            "package_digest": handoff.get("package_digest", ""),
                            "admission_id": self.claim.admission.id,
                        },
                    )
            except Exception:
                pass
            return {
                "status": "interrupted",
                "result": last.get("content", ""),
                "handoff": handoff,
            }
        return {"status": "completed", "result": last["content"]}
