"""Completion gate: refuse to mark work complete while planned checks fail."""

from __future__ import annotations

import json
from dataclasses import dataclass

from deep_harness.application.config import StopGateSettings, load_stop_gate_settings
from deep_harness.domain.context_policy import WRITE_TOOLS
from deep_harness.domain.shell_contract import TERMINAL_TOOL


@dataclass
class GateResult:
    ok: bool
    missing: tuple[str, ...] = ()
    checks: tuple[dict, ...] = ()
    feedback: str = ""
    reason: str = ""


def _text(message: dict) -> str:
    content = message.get("content", "")
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


class StopGate:
    def __init__(self, settings: StopGateSettings | None = None):
        self.settings = settings or load_stop_gate_settings()

    async def evaluate(self, runtime, messages=None, answer: str | None = None) -> GateResult:
        settings = getattr(runtime, "stop_gate_settings", None) or self.settings
        if not settings.enabled:
            return GateResult(True)
        checks: list[dict] = []
        missing: list[str] = []
        session = runtime.session
        job_id = getattr(runtime, "job_id", None)
        from deep_harness.application.tasks import TaskService

        service = TaskService(runtime.store, getattr(runtime, "executions", None))
        task = None
        if job_id:
            # Job-owned task ledgers are host-managed stage plans: stage
            # completion and acceptance evidence are enforced by JobService
            # (accepted/verified), so the Stop Gate must not read their pending
            # future stages as unfinished work for the current attempt.
            task = None
        else:
            task = await service.get_for_session(session.id)

        if task is not None and settings.require_open_steps_closed:
            open_rows = [
                step
                for step in task.get("plan", [])
                if step.get("status") in {"in_progress", "pending"}
            ]
            # A plan whose every step is done/skipped/blocked has no open steps.
            if open_rows:
                checks.append({"check": "open_steps", "ok": False, "count": len(open_rows)})
                for step in open_rows[:8]:
                    missing.append(f"step_open:{step['id']}:{step.get('title', '')}")
            else:
                checks.append({"check": "open_steps", "ok": True})

            for step in task.get("plan", []):
                if step.get("status") == "done" and step.get("requires_evidence", True):
                    if not step.get("evidence_refs"):
                        checks.append(
                            {"check": "evidence_refs", "ok": False, "step_id": step["id"]}
                        )
                        missing.append(f"evidence_missing:{step['id']}")
                    else:
                        checks.append(
                            {"check": "evidence_refs", "ok": True, "step_id": step["id"]}
                        )
        else:
            checks.append({"check": "open_steps", "ok": True, "skipped": task is None})

        command = getattr(runtime, "verification_command", None)
        if settings.require_verification and command:
            verification = await self._verification(runtime, messages, command)
            checks.append({"check": "verification", **verification})
            if verification["status"] != "passed":
                missing.append(f"verification:{verification['status']}")
        else:
            checks.append(
                {"check": "verification", "ok": True, "skipped": not bool(command)}
            )

        if answer is not None and task is not None and getattr(runtime, "job_id", None):
            # Job stages with a verify definition must emit the JSON stage contract;
            # JobService.accepted enforces it again, but reject obvious prose early.
            pass

        if not missing:
            return GateResult(True, checks=tuple(checks))
        feedback_lines = [
            "Stop Gate rejected completion. Missing checks:",
            *[f"- {item}" for item in missing[:12]],
            "Resolve each item (run the verification command, close or block open task steps "
            "with evidence, or add resolvable evidence refs), then reply again. Do not claim "
            "checks passed without host-verifiable evidence.",
        ]
        feedback = "\n".join(feedback_lines)[: settings.feedback_max_chars]
        reason = missing[0].split(":", 1)[0]
        return GateResult(
            False,
            missing=tuple(missing),
            checks=tuple(checks),
            feedback=feedback,
            reason=reason,
        )

    async def _verification(self, runtime, messages, command: str) -> dict:
        claim = runtime.claim
        receipts = getattr(runtime, "receipts", None)
        receipt = None
        if receipts is not None and hasattr(receipts, "latest_verification"):
            try:
                receipt = await receipts.latest_verification(claim, command)
            except Exception:
                receipt = None
        if receipt and type(receipt.get("exit_code")) is int:
            if receipt["exit_code"] == 0:
                return {"ok": True, "status": "passed", "command": command}
            return {
                "ok": False,
                "status": "failed",
                "command": command,
                "exit_code": receipt["exit_code"],
            }
        if messages is None:
            try:
                messages = await runtime.store.history(
                    runtime.session.id, admission_id=claim.admission.id
                )
            except Exception:
                messages = []
        calls = {}
        last_write_index = -1
        last_verify = None
        for index, message in enumerate(messages):
            for call in message.get("tool_calls") or []:
                if call.get("id"):
                    calls[call["id"]] = call
            if message.get("role") != "tool":
                continue
            call = calls.get(message.get("tool_call_id"), {})
            name = message.get("name") or call.get("name")
            if name in WRITE_TOOLS:
                last_write_index = index
            if name != TERMINAL_TOOL:
                continue
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            if args.get("command") != command and args.get("argv") != command:
                continue
            try:
                payload = json.loads(_text(message))
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict) and type(payload.get("exit_code")) is int:
                last_verify = (index, payload["exit_code"], payload)
        if last_verify is None:
            return {"ok": False, "status": "not_run", "command": command}
        index, exit_code, _payload = last_verify
        if exit_code != 0:
            return {
                "ok": False,
                "status": "failed",
                "command": command,
                "exit_code": exit_code,
            }
        if last_write_index > index:
            return {
                "ok": False,
                "status": "stale",
                "command": command,
                "reason": "workspace changed after last verification; re-run the command",
            }
        return {"ok": True, "status": "passed", "command": command}
