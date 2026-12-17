"""Pure task-ledger state transitions, validation and failure fingerprints."""

from __future__ import annotations

import hashlib
import json
import re
from time import time

from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError

STEP_STATUSES = ("pending", "in_progress", "blocked", "done", "failed", "skipped")
MAX_STEPS = 20
MAX_TITLE_CHARS = 200
FACT_KEYS = (
    "files_read",
    "files_changed",
    "commands",
    "approvals",
    "decisions",
    "blockers",
    "open_questions",
    "next_step",
    "budget_snapshot",
)
_FINGERPRINT_NOISE = re.compile(
    r"(?i)(?:[a-z]:)?(?:/[\w .-]+)+\\(?:tmp|temp)\\?\S*"
    r"|\b\d{4}-\d\d-\d\d[ t]\d\d:\d\d:\d\d(?:\.\d+)?\b"
)


def empty_facts() -> dict:
    return {
        "files_read": [],
        "files_changed": [],
        "commands": [],
        "approvals": [],
        "decisions": [],
        "blockers": [],
        "open_questions": [],
        "next_step": "",
        "budget_snapshot": {},
    }


def normalize_step(value: dict, *, now: float | None = None) -> dict:
    step_id = str(value.get("id") or "").strip()
    title = str(value.get("title") or "").strip()
    if not step_id or len(step_id) > 64:
        raise DomainError("task_invalid_transition", "Step id is required (max 64 chars)")
    if not title or len(title) > MAX_TITLE_CHARS:
        raise DomainError(
            "task_invalid_transition", f"Step title is required (max {MAX_TITLE_CHARS} chars)"
        )
    status = value.get("status") or "pending"
    if status not in STEP_STATUSES:
        raise DomainError("task_invalid_transition", f"Unknown step status: {status}")
    depends = [str(item) for item in value.get("depends_on") or []]
    if step_id in depends:
        raise DomainError("task_invalid_transition", "A step cannot depend on itself")
    refs = [str(item) for item in value.get("evidence_refs") or []]
    return {
        "id": step_id,
        "title": title,
        "status": status,
        "depends_on": depends,
        "evidence_refs": refs,
        "attempt": int(value.get("attempt") or 0),
        "blocker": value.get("blocker"),
        "requires_evidence": bool(value.get("requires_evidence", True)),
        "updated_at": float(value.get("updated_at") or now or time()),
    }


def validate_plan(steps: list[dict]) -> list[dict]:
    if not steps:
        raise DomainError("task_invalid_transition", "A task plan needs at least one step")
    if len(steps) > MAX_STEPS:
        raise DomainError("task_invalid_transition", f"A plan supports at most {MAX_STEPS} steps")
    normalized = [normalize_step(step) for step in steps]
    ids = [step["id"] for step in normalized]
    if len(set(ids)) != len(ids):
        raise DomainError("task_invalid_transition", "Step ids must be unique")
    known = set(ids)
    for step in normalized:
        for dep in step["depends_on"]:
            if dep not in known:
                raise DomainError(
                    "task_invalid_transition", f"Step {step['id']} depends on unknown {dep}"
                )
        if step["status"] == "blocked" and not step.get("blocker"):
            raise DomainError("task_invalid_transition", "Blocked steps require a blocker")
    _assert_acyclic(normalized)
    return normalized


def _assert_acyclic(steps: list[dict]) -> None:
    graph = {step["id"]: list(step["depends_on"]) for step in steps}
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> None:
        if node in visited:
            return
        if node in visiting:
            raise DomainError("task_invalid_transition", "Step dependencies contain a cycle")
        visiting.add(node)
        for dep in graph.get(node, ()):
            visit(dep)
        visiting.discard(node)
        visited.add(node)

    for node in graph:
        visit(node)


def transition(
    step: dict, status: str, *, blocker: str | None = None, now: float | None = None
) -> dict:
    if status not in STEP_STATUSES:
        raise DomainError("task_invalid_transition", f"Unknown step status: {status}")
    current = step.get("status", "pending")
    allowed = {
        "pending": {"in_progress", "blocked", "skipped", "done"},
        "in_progress": {"done", "blocked", "failed", "pending"},
        "blocked": {"pending", "in_progress", "skipped", "failed"},
        "failed": {"in_progress", "pending", "blocked", "skipped"},
        "done": {"in_progress"},
        "skipped": {"pending", "in_progress"},
    }
    if status != current and status not in allowed.get(current, set()):
        raise DomainError("task_invalid_transition", f"Cannot move step from {current} to {status}")
    if status == "blocked" and not (blocker or "").strip():
        raise DomainError("task_invalid_transition", "Blocked steps require a blocker")
    updated = dict(step)
    updated["status"] = status
    updated["updated_at"] = now or time()
    if status == "blocked":
        updated["blocker"] = str(blocker).strip()
    elif status in {"pending", "in_progress", "done", "skipped"}:
        updated["blocker"] = None
    if status == "in_progress":
        updated["attempt"] = int(step.get("attempt", 0)) + 1
    return updated


def open_steps(plan: list[dict]) -> list[dict]:
    return [step for step in plan if step.get("status") in {"in_progress", "pending", "failed"}]


def normalize_failure_digest(text: str) -> str:
    cleaned = _FINGERPRINT_NOISE.sub("", text or "")
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    stable = "\n".join(lines[:40])
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()


def failure_fingerprint(
    task_id: str,
    step_id: str,
    kind: str,
    *,
    verify: dict | None = None,
    files_changed: list | tuple = (),
) -> str:
    digest = fingerprint(
        {
            "task_id": task_id,
            "step_id": step_id,
            "kind": kind,
            "verify": verify or {},
            "changed_files_digest": fingerprint(
                sorted(
                    (row.get("path", ""), row.get("sha256_prefix", ""))
                    if isinstance(row, dict)
                    else tuple(row)
                    for row in files_changed
                )
            ),
        }
    )
    return digest


def normalize_facts(value: dict | None) -> dict:
    facts = empty_facts()
    if not isinstance(value, dict):
        return facts
    for key in FACT_KEYS:
        if key in value and value[key] is not None:
            facts[key] = value[key]
    return facts


def json_dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
