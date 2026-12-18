"""Deterministic context-window policy, compression ladder and Summary V2.

Every function here is pure over project-shaped message dicts. The runtime's
ContextProjector supplies durable state (head, Task Ledger, pinned blocks) and
persists the resulting plan; this module decides what the model sees.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from deep_harness.domain.context_workbench import ContinuationPackage
from deep_harness.domain.evidence_ledger import extract_evidence
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.domain.shell_contract import TERMINAL_TOOL

KERNEL_VERSION = "kernel-v3"
SUMMARY_SCHEMA = "summary-v2"
LEVELS = ("L0", "L1", "L2", "L3", "L4")

READ_TOOLS = frozenset(
    {
        "read",
        "read_files",
        "search_files",
        "symbols",
        "code_navigation",
        "list_files",
        "context_pack",
        "repo_map",
        "load_skill",
        "web_search",
        "web_fetch",
        "web_extract",
        "web_research",
    }
)
WRITE_TOOLS = frozenset({"write", "write_output", "edit", "apply_patch"})
COMPACTED_TOOL_TEXT = "[compacted; see evidence ledger]"
SKELETON_MARKER = (
    "\n[... tool output compacted (L1); re-run the tool if the details are needed ...]\n"
)
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{1,63}")
CJK_RUN = re.compile(r"[\u4e00-\u9fff]{2,16}")
STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "your",
        "have",
        "code",
        "file",
        "files",
        "function",
        "class",
        "method",
        "please",
        "need",
        "find",
        "查看",
        "分析",
        "代码",
        "项目",
        "文件",
        "函数",
        "这个",
        "一下",
        "如何",
        "什么",
        "问题",
    }
)


@dataclass(frozen=True)
class ContextPolicy:
    version: str = KERNEL_VERSION
    token_budget_ratio: float = 0.90
    soft_ratio: float = 0.65
    compact_ratio: float = 0.80
    keep_recent_turns: int = 2
    keep_recent_tool_outputs: int = 3
    skeleton_head_chars: int = 400
    skeleton_tail_chars: int = 200
    summary_max_tokens: int = 1200
    summary_mode: str = "extractive"
    summary_model_calls_per_compaction: int = 1
    summary_max_tokens_per_run: int = 4
    pinned_facts_max_tokens: int = 800
    estimated_safety_margin: float = 1.10
    max_context_characters: int = 0
    max_snippet_lines: int = 60
    evidence_ledger_tokens: int = 900

    @classmethod
    def from_settings(cls, settings) -> ContextPolicy:
        values = settings.model_dump() if hasattr(settings, "model_dump") else dict(settings)
        allowed = {field_name for field_name in cls.__dataclass_fields__}
        clean = {key: value for key, value in values.items() if key in allowed}
        return cls(**clean)

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


@dataclass(frozen=True)
class UsageReport:
    window_tokens: int | None
    output_reserve_tokens: int
    effective_input_tokens: int
    fixed_tokens: int
    pinned_tokens: int
    summary_tokens: int
    history_tokens: int
    projected_total_tokens: int
    chars: int
    chars_limit: int | None
    bytes_limit: int | None
    estimated: bool
    encoding: str | None
    level: str
    components: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "window_tokens": self.window_tokens,
            "output_reserve_tokens": self.output_reserve_tokens,
            "effective_input_tokens": self.effective_input_tokens,
            "fixed_tokens": self.fixed_tokens,
            "pinned_tokens": self.pinned_tokens,
            "summary_tokens": self.summary_tokens,
            "history_tokens": self.history_tokens,
            "projected_total_tokens": self.projected_total_tokens,
            "chars": self.chars,
            "chars_limit": self.chars_limit,
            "bytes_limit": self.bytes_limit,
            "estimated": self.estimated,
            "encoding": self.encoding,
            "level": self.level,
            "components": dict(self.components),
        }


@dataclass(frozen=True)
class HeadView:
    dropped_ids: frozenset[str] = frozenset()
    revision: int = 0
    summary: str = ""
    summary_json: dict | None = None
    policy_version: str = KERNEL_VERSION


@dataclass(frozen=True)
class PinnedBlock:
    kind: str
    content: str
    digest: str = ""

    def message(self) -> dict:
        digest = self.digest or fingerprint(self.content)
        return {
            "id": f"context-pinned:{self.kind}:{digest[:12]}",
            "role": "system",
            "content": self.content,
            "synthetic": True,
            "pinned_kind": self.kind,
        }


@dataclass(frozen=True)
class ProjectedContext:
    prompt: str
    messages: list[dict]
    digest: str
    usage: UsageReport
    level: str
    applied_ops: tuple[str, ...]
    prefix_fingerprint: str
    dynamic_fingerprint: str
    tools: list[dict] | None = None
    archived_ids: tuple[str, ...] = ()
    summary: dict | None = None
    requires_commit: bool = False
    revision: int = 0


@dataclass(frozen=True)
class ProjectionPlan:
    projected: list[dict]
    level: str
    applied_ops: tuple[str, ...]
    usage: UsageReport
    summary_json: dict | None = None
    summary_text: str = ""
    summary_digest: str = ""
    facts_digest: str = ""
    archived: tuple[dict, ...] = ()
    dropped_ids: frozenset[str] = frozenset()
    requires_commit: bool = False
    expected_revision: int = 0
    revision: int = 0
    exhausted: bool = False
    integrity_missing: tuple[str, ...] = ()
    reason: str = ""
    dynamic_fingerprint: str = ""
    pinned_fingerprint: str = ""
    persisted_levels: tuple[str, ...] = ()
    tokens_before: int = 0


# ---------------------------------------------------------------------------
# Message model helpers
# ---------------------------------------------------------------------------


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def content_text(message: dict) -> str:
    value = message.get("content", "")
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def tool_call_index(messages: list[dict]) -> dict[str, dict]:
    index: dict[str, dict] = {}
    for message in messages:
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict) and call.get("id"):
                index[call["id"]] = call
    return index


def _turn_complete(segment: list[dict]) -> bool:
    if not segment or segment[-1].get("role") != "assistant" or segment[-1].get("tool_calls"):
        return False
    return not pairing_errors(segment)


def pairing_errors(messages: list[dict]) -> list[str]:
    """Return unresolved tool_call / tool-result pairing problems."""
    errors: list[str] = []
    pending: set[str] = set()
    seen_calls: set[str] = set()
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                call_id = call.get("id") if isinstance(call, dict) else None
                if call_id:
                    pending.add(call_id)
                    seen_calls.add(call_id)
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in seen_calls:
                errors.append(f"orphan_tool:{call_id or message.get('id', '?')}")
            else:
                pending.discard(call_id)
    for call_id in sorted(pending):
        errors.append(f"missing_tool:{call_id}")
    return errors


@dataclass(frozen=True)
class Turn:
    messages: list[dict]
    complete: bool

    @property
    def ids(self) -> list[str]:
        return [message["id"] for message in self.messages]


def split_turns(messages: list[dict]) -> list[Turn]:
    if not messages:
        return []
    indices = [index for index, message in enumerate(messages) if message.get("role") == "user"]
    turns: list[Turn] = []
    if not indices:
        return [Turn(messages, _turn_complete(messages))]
    if indices[0] > 0:
        segment = messages[: indices[0]]
        turns.append(Turn(segment, _turn_complete(segment)))
    for order, start in enumerate(indices):
        end = indices[order + 1] if order + 1 < len(indices) else len(messages)
        segment = messages[start:end]
        turns.append(Turn(segment, _turn_complete(segment)))
    return turns


def protected_tool_indices(messages: list[dict], keep_recent: int) -> set[int]:
    """Indices of tool messages L1/L2 must never compact."""
    protected: set[int] = set()
    tool_indices = [
        index for index, message in enumerate(messages) if message.get("role") == "tool"
    ]
    protected.update(tool_indices[-keep_recent:] if keep_recent > 0 else [])
    if messages:
        protected.add(len(messages) - 1)
    # Tool messages that answer calls of an incomplete trailing exchange are
    # kept verbatim until the exchange resolves.
    trailing_open = False
    for message in reversed(messages):
        role = message.get("role")
        if role == "assistant" and message.get("tool_calls"):
            trailing_open = True
            continue
        if role == "user":
            break
        if role == "assistant":
            break
    if trailing_open:
        protected.update(tool_indices[-keep_recent:] if keep_recent > 0 else [])
    return protected


def _old_tool_indices(messages: list[dict], keep_recent: int) -> list[int]:
    protected = protected_tool_indices(messages, keep_recent)
    return [
        index
        for index, message in enumerate(messages)
        if message.get("role") == "tool" and index not in protected
    ]


def skeletonize_text(text: str, *, head_chars: int, tail_chars: int) -> str:
    if len(text) <= head_chars + tail_chars + len(SKELETON_MARKER):
        return text
    head = text[:head_chars]
    tail = text[-tail_chars:] if tail_chars > 0 else ""
    return head + SKELETON_MARKER + tail


def apply_skeleton(messages: list[dict], policy: ContextPolicy) -> list[dict]:
    old = set(_old_tool_indices(messages, policy.keep_recent_tool_outputs))
    if not old:
        return messages
    result = []
    for index, message in enumerate(messages):
        if index in old:
            text = content_text(message)
            shortened = skeletonize_text(
                text,
                head_chars=policy.skeleton_head_chars,
                tail_chars=policy.skeleton_tail_chars,
            )
            if shortened != text:
                result.append({**message, "content": shortened})
                continue
        result.append(message)
    return result


def evidence_ledger_message(
    messages: list[dict], *, history_already_compacted: list[str] | None = None
) -> dict | None:
    ledger = extract_evidence(messages, limit_chars=12000)
    if not ledger:
        return None
    digest = fingerprint(ledger)
    return {
        "id": f"evidence-ledger:{digest[:16]}",
        "role": "user",
        "content": "Compacted tool evidence (re-run a tool to re-read details):\n" + ledger,
        "synthetic": True,
    }


def apply_ledger(
    messages: list[dict],
    policy: ContextPolicy,
    *,
    keep_recent: int | None = None,
) -> list[dict]:
    keep = policy.keep_recent_tool_outputs if keep_recent is None else keep_recent
    old = set(_old_tool_indices(messages, keep))
    if not old:
        return messages
    result = []
    for index, message in enumerate(messages):
        if index in old:
            result.append({**message, "content": COMPACTED_TOOL_TEXT})
        else:
            result.append(message)
    ledger = evidence_ledger_message(messages)
    if ledger is not None:
        result.append(ledger)
    return result


# ---------------------------------------------------------------------------
# Summary V2 (extractive, deterministic)
# ---------------------------------------------------------------------------


def empty_summary() -> dict:
    return {
        "schema": SUMMARY_SCHEMA,
        "goal": "",
        "acceptance": [],
        "constraints": [],
        "confirmed_facts": [],
        "decisions": [],
        "files_read": [],
        "files_changed": [],
        "commands": [],
        "approvals": [],
        "open_questions": [],
        "next_step": "",
        "source": {"archived_revisions": [], "message_count": 0, "digest": ""},
    }


def normalize_summary(value: dict | None) -> dict:
    summary = empty_summary()
    if not value:
        return summary
    if value.get("schema") not in {None, SUMMARY_SCHEMA}:
        raise DomainError("context_integrity_failed", "Unsupported summary schema")
    for key in summary:
        if key in value and value[key] is not None:
            summary[key] = value[key]
    source = value.get("source") or {}
    summary["source"] = {
        "archived_revisions": list(source.get("archived_revisions") or []),
        "message_count": int(source.get("message_count") or 0),
        "digest": str(source.get("digest") or ""),
    }
    return summary


def _parse_payload(message: dict) -> dict | None:
    if message.get("role") != "tool":
        return None
    try:
        payload = json.loads(content_text(message))
    except (ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _read_rows(payload: dict) -> list[dict]:
    if isinstance(payload.get("files"), list):
        return [row for row in payload["files"] if isinstance(row, dict)]
    if payload.get("path"):
        return [payload]
    return []


def _sha_prefix(value) -> str:
    return value[:12] if isinstance(value, str) else ""


def extract_message_facts(messages: list[dict]) -> dict:
    """Extract authoritative observations from project-shaped messages."""
    calls = tool_call_index(messages)
    files_read: dict[str, dict] = {}
    files_changed: dict[str, dict] = {}
    commands: list[dict] = []
    facts: list[dict] = []
    for message in messages:
        if message.get("role") != "tool":
            continue
        call = calls.get(message.get("tool_call_id"), {})
        tool = message.get("name") or call.get("name") or ""
        payload = _parse_payload(message)
        if payload is None:
            continue
        call_id = message.get("tool_call_id") or message.get("id", "")
        if tool in {"read", "read_files"}:
            for row in _read_rows(payload):
                path = row.get("path")
                if not isinstance(path, str):
                    continue
                first = row.get("first_line", row.get("offset"))
                last = row.get("last_line")
                existing = files_read.setdefault(
                    path, {"path": path, "ranges": [], "sha256_prefix": ""}
                )
                if isinstance(first, int) and isinstance(last, int) and last >= first:
                    if [first, last] not in existing["ranges"]:
                        existing["ranges"].append([first, last])
                sha = _sha_prefix(row.get("sha256"))
                if sha:
                    existing["sha256_prefix"] = sha
                if sha or (isinstance(first, int) and isinstance(last, int)):
                    ref = f"{path}:{first}-{last}" if first and last else path
                    facts.append({"text": f"Read {path}", "ref": ref, "source": "tool"})
        elif tool in WRITE_TOOLS:
            for row in _read_rows(payload):
                path = row.get("path")
                if not isinstance(path, str):
                    continue
                files_changed[path] = {
                    "path": path,
                    "sha256_prefix": _sha_prefix(row.get("sha256")),
                    "effect_id": call_id,
                    "mode": tool,
                }
                facts.append(
                    {
                        "text": f"Changed {path} ({tool})",
                        "ref": f"effect:{call_id}",
                        "source": "tool",
                    }
                )
        elif tool == TERMINAL_TOOL:
            exit_code = payload.get("exit_code")
            if type(exit_code) is int:
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                command = str(args.get("command") or args.get("argv") or "")[:300]
                commands.append(
                    {
                        "command": command,
                        "exit_code": exit_code,
                        "tool_call_id": call_id,
                        "purpose": str(args.get("purpose", "general")),
                    }
                )
                facts.append(
                    {
                        "text": f"Command exited {exit_code}: {command[:120]}",
                        "ref": f"tool:{call_id}",
                        "source": "tool",
                    }
                )
    return {
        "files_read": [files_read[path] for path in sorted(files_read)],
        "files_changed": [files_changed[path] for path in sorted(files_changed)],
        "commands": commands,
        "confirmed_facts": facts,
    }


def _merge_unique(
    rows: list[dict], incoming: list[dict], key_fields: tuple[str, ...]
) -> list[dict]:
    index = {}
    order = []
    for row in [*rows, *incoming]:
        if not isinstance(row, dict):
            continue
        key = tuple(str(row.get(field_name, "")) for field_name in key_fields)
        if key not in index:
            order.append(key)
        index[key] = {**index.get(key, {}), **row}
    return [index[key] for key in order]


def _merge_scalars(rows: list[str], incoming: list[str]) -> list[str]:
    seen = set()
    result = []
    for value in [*rows, *incoming]:
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip()
        if text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _merge_ranges(existing: list, incoming: list) -> list:
    merged = [list(item) for item in existing if isinstance(item, list) and len(item) == 2]
    for item in incoming:
        if not (isinstance(item, list) and len(item) == 2):
            continue
        merged.append(list(item))
    merged.sort(key=lambda row: (row[0], row[1]))
    compacted: list[list[int]] = []
    for start, end in merged:
        if compacted and start <= compacted[-1][1] + 1:
            compacted[-1][1] = max(compacted[-1][1], end)
        else:
            compacted.append([start, end])
    return compacted


def _excerpt(text: str, limit: int) -> str:
    clean = " ".join(str(text).split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def build_summary_v2(
    previous: dict | None,
    archived_messages: list[dict],
    *,
    revision: int = 1,
    goal: str | None = None,
    acceptance: list[str] | None = None,
    extra: dict | None = None,
    user_messages: list[dict] | None = None,
) -> dict:
    """Deterministic extractive Summary V2 from archived messages and receipts."""
    summary = normalize_summary(previous)
    extracted = extract_message_facts(archived_messages)
    extra = extra or {}

    goal_text = (goal or "").strip() or summary.get("goal") or extra.get("goal") or ""
    users = (
        user_messages
        if user_messages is not None
        else [message for message in archived_messages if message.get("role") == "user"]
    )
    first_user = next((content_text(m).strip() for m in users if content_text(m).strip()), "")
    if not goal_text:
        goal_text = _excerpt(first_user, 200) if first_user else ""
    summary["goal"] = goal_text
    acceptance_rows = acceptance if acceptance is not None else extra.get("acceptance")
    if acceptance_rows:
        summary["acceptance"] = _merge_scalars(summary.get("acceptance", []), list(acceptance_rows))
    if not summary.get("acceptance") and goal_text:
        summary["acceptance"] = [f"Complete the request: {_excerpt(goal_text, 160)}"]
    summary["constraints"] = _merge_scalars(
        summary.get("constraints", []), list(extra.get("constraints") or [])
    )
    summary["confirmed_facts"] = _merge_unique(
        summary.get("confirmed_facts", []),
        extracted["confirmed_facts"][-120:],
        ("text", "ref"),
    )[-80:]
    summary["decisions"] = _merge_unique(
        summary.get("decisions", []), list(extra.get("decisions") or []), ("text", "ref")
    )[-40:]

    read_index = {row["path"]: row for row in summary.get("files_read", []) if row.get("path")}
    for row in extracted["files_read"]:
        existing = read_index.setdefault(
            row["path"], {"path": row["path"], "ranges": [], "sha256_prefix": ""}
        )
        existing["ranges"] = _merge_ranges(existing.get("ranges", []), row.get("ranges", []))
        if row.get("sha256_prefix"):
            existing["sha256_prefix"] = row["sha256_prefix"]
    summary["files_read"] = [read_index[path] for path in sorted(read_index)]

    changed_index = {
        row["path"]: row for row in summary.get("files_changed", []) if row.get("path")
    }
    for row in extracted["files_changed"]:
        changed_index[row["path"]] = {**changed_index.get(row["path"], {}), **row}
    summary["files_changed"] = [changed_index[path] for path in sorted(changed_index)]

    summary["commands"] = _merge_unique(
        summary.get("commands", []), extracted["commands"], ("command", "exit_code")
    )[-16:]
    if extra.get("approvals"):
        summary["approvals"] = _merge_unique(
            summary.get("approvals", []), list(extra["approvals"]), ("interaction_id",)
        )[-32:]
    if extra.get("open_questions") is not None:
        summary["open_questions"] = _merge_scalars(
            summary.get("open_questions", []), list(extra["open_questions"])
        )
    if extra.get("next_step"):
        summary["next_step"] = str(extra["next_step"])[:500]
    source = summary.get("source", {})
    revisions = list(source.get("archived_revisions") or [])
    if revision not in revisions:
        revisions.append(revision)
    source["archived_revisions"] = revisions[-64:]
    source["message_count"] = int(source.get("message_count") or 0) + len(archived_messages)
    source["digest"] = fingerprint(
        {
            "messages": [m.get("id") for m in archived_messages],
            "previous": source.get("digest", ""),
            "revision": revision,
        }
    )
    summary["source"] = source
    return summary


def summary_facts_digest(summary: dict | None) -> str:
    if not summary:
        return ""
    keys = ("files_read", "files_changed", "commands", "approvals", "confirmed_facts")
    return fingerprint({key: summary.get(key, []) for key in keys})


def render_summary(summary: dict, *, max_chars: int | None = None) -> str:
    summary = normalize_summary(summary)
    lines: list[str] = []
    if summary["goal"]:
        lines.append(f"Goal: {summary['goal']}")
    for title, key in (
        ("Acceptance", "acceptance"),
        ("Constraints", "constraints"),
        ("Confirmed facts", "confirmed_facts"),
        ("Decisions", "decisions"),
        ("Open questions", "open_questions"),
    ):
        rows = summary.get(key) or []
        if not rows:
            continue
        lines.append(f"{title}:")
        for row in rows[:24]:
            if isinstance(row, dict):
                ref = f" [{row.get('ref', '')}]" if row.get("ref") else ""
                lines.append(f"- {row.get('text', '')}{ref}")
            else:
                lines.append(f"- {row}")
    if summary.get("files_read"):
        lines.append("Files read:")
        for row in summary["files_read"][:32]:
            ranges = ", ".join(f"{start}-{end}" for start, end in row.get("ranges", [])[:4])
            sha = f" sha:{row['sha256_prefix']}" if row.get("sha256_prefix") else ""
            lines.append(f"- {row['path']}{' (' + ranges + ')' if ranges else ''}{sha}")
    if summary.get("files_changed"):
        lines.append("Files changed:")
        for row in summary["files_changed"][:32]:
            sha = f" sha:{row['sha256_prefix']}" if row.get("sha256_prefix") else ""
            effect = f" effect:{row['effect_id']}" if row.get("effect_id") else ""
            lines.append(f"- {row['path']} [{row.get('mode', 'write')}{sha}{effect}]")
    if summary.get("commands"):
        lines.append("Commands:")
        for row in summary["commands"][-16:]:
            lines.append(
                f"- {row.get('command', '')} -> exit {row.get('exit_code')}"
                f" ({row.get('purpose', 'general')})"
            )
    if summary.get("approvals"):
        lines.append("Approvals:")
        for row in summary["approvals"][-16:]:
            lines.append(
                f"- {row.get('interaction_id', '')} {row.get('decision', '')} {row.get('tool', '')}"
            )
    if summary.get("next_step"):
        lines.append(f"Next step: {summary['next_step']}")
    text = "\n".join(lines)
    if max_chars and len(text) > max_chars:
        head = text[: max(0, max_chars - 40)]
        cut = head.rfind("\n")
        if cut > max_chars // 2:
            head = head[:cut]
        text = head + "\n[summary truncated to fit the token budget]"
    return text


def check_summary_integrity(summary: dict, archived_messages: list[dict]) -> list[str]:
    missing: list[str] = []
    if not str(summary.get("goal") or "").strip():
        missing.append("goal")
    if not summary.get("acceptance"):
        missing.append("acceptance")
    facts = extract_message_facts(archived_messages)
    changed = {row["path"] for row in summary.get("files_changed", []) if row.get("path")}
    for row in facts["files_changed"]:
        if row["path"] not in changed:
            missing.append(f"files_changed:{row['path']}")
    commands = {
        (row.get("command", ""), row.get("exit_code")) for row in summary.get("commands", [])
    }
    for row in facts["commands"][-8:]:
        if (row["command"], row["exit_code"]) not in commands:
            missing.append(f"command:{row['command'][:60]}:{row['exit_code']}")
    return missing


# ---------------------------------------------------------------------------
# Projection planning (L0-L4)
# ---------------------------------------------------------------------------


@dataclass
class _Budget:
    effective: int
    soft: int
    compact: int
    fixed_tokens: int
    fixed_chars: int
    fixed_bytes: int
    max_chars: int | None
    max_bytes: int | None


def _summary_message(revision: int, text: str) -> dict:
    return {
        "id": f"context-summary:{revision}",
        "role": "user",
        "content": "Archived context summary (authoritative history):\n" + text,
        "synthetic": True,
    }


def _make_usage(
    *,
    window_tokens: int | None,
    output_reserve: int,
    effective: int,
    fixed_tokens: int,
    pinned_tokens: int,
    summary_tokens: int,
    history_tokens: int,
    total_tokens: int,
    chars: int,
    chars_limit: int | None,
    bytes_limit: int | None,
    estimated: bool,
    encoding: str | None,
    level: str,
    soft: int,
    compact: int,
) -> UsageReport:
    return UsageReport(
        window_tokens=window_tokens,
        output_reserve_tokens=output_reserve,
        effective_input_tokens=effective,
        fixed_tokens=fixed_tokens,
        pinned_tokens=pinned_tokens,
        summary_tokens=summary_tokens,
        history_tokens=history_tokens,
        projected_total_tokens=total_tokens,
        chars=chars,
        chars_limit=chars_limit,
        bytes_limit=bytes_limit,
        estimated=estimated,
        encoding=encoding,
        level=level,
        components={
            "prefix": fixed_tokens,
            "tools": 0,
            "pinned": pinned_tokens,
            "summary": summary_tokens,
            "working": history_tokens,
            "soft_trigger_tokens": soft,
            "compact_trigger_tokens": compact,
        },
    )


def plan_projection(
    *,
    policy: ContextPolicy,
    messages: list[dict],
    head: HeadView | None = None,
    prompt_tokens: int = 0,
    tools_tokens: int = 0,
    prompt_chars: int = 0,
    tools_chars: int = 0,
    prompt_bytes: int = 0,
    tools_bytes: int = 0,
    pinned_blocks: list[PinnedBlock] | tuple[PinnedBlock, ...] = (),
    continuation: ContinuationPackage | None = None,
    window_tokens: int,
    output_reserve_tokens: int = 0,
    count_text: Callable[[str], int],
    count_messages: Callable[[list[dict]], int],
    max_context_bytes: int | None = None,
    max_tokens_override: int | None = None,
    force: str | None = None,
    reason: str = "",
    summary_extra: dict | None = None,
    estimated: bool = False,
    encoding: str | None = None,
) -> ProjectionPlan:
    """Compute the projected view for one model call without side effects."""
    head = head or HeadView()
    blocks = list(pinned_blocks)
    pinned_fingerprint = fingerprint(
        [block.digest or fingerprint(block.content) for block in blocks]
    )
    dynamic_fingerprint = fingerprint(
        [[block.kind, block.digest or fingerprint(block.content)] for block in blocks]
    )
    effective = max(
        1, int((window_tokens - max(0, output_reserve_tokens)) * policy.token_budget_ratio)
    )
    if max_tokens_override is not None:
        effective = max(1, min(effective, max_tokens_override))
    soft = max(1, int(effective * policy.soft_ratio))
    compact = max(1, int(effective * policy.compact_ratio))
    chars_limit = policy.max_context_characters if policy.max_context_characters > 0 else None
    budget = _Budget(
        effective=effective,
        soft=soft,
        compact=compact,
        fixed_tokens=prompt_tokens + tools_tokens,
        fixed_chars=prompt_chars + tools_chars,
        fixed_bytes=prompt_bytes + tools_bytes,
        max_chars=chars_limit,
        max_bytes=max_context_bytes,
    )
    remaining = [message for message in messages if message.get("id") not in head.dropped_ids]
    previous_summary = normalize_summary(head.summary_json) if head.summary_json else None
    previous_text = (
        render_summary(previous_summary, max_chars=max(200, policy.summary_max_tokens * 4))
        if previous_summary
        else head.summary
    )
    summary_char_cap = max(200, policy.summary_max_tokens * 4)

    baseline_tokens = 0

    def measure(history: list[dict], summary_text: str):
        prefix_messages: list[dict] = []
        summary_tokens = 0
        if summary_text:
            summary_msg = _summary_message(head.revision, summary_text)
            prefix_messages.append(summary_msg)
            summary_tokens = count_messages([summary_msg])
        block_messages = [block.message() for block in blocks]
        prefix_messages.extend(block_messages)
        pinned_tokens = count_messages(block_messages) if block_messages else 0
        history_tokens = count_messages(history) if history else 0
        total_tokens = budget.fixed_tokens + summary_tokens + pinned_tokens + history_tokens
        all_messages = [*prefix_messages, *history]
        chars = budget.fixed_chars + len(canonical_json(all_messages))
        byte_size = budget.fixed_bytes + len(canonical_json(all_messages).encode("utf-8"))
        usage = _make_usage(
            window_tokens=window_tokens,
            output_reserve=output_reserve_tokens,
            effective=budget.effective,
            fixed_tokens=budget.fixed_tokens,
            pinned_tokens=pinned_tokens,
            summary_tokens=summary_tokens,
            history_tokens=history_tokens,
            total_tokens=total_tokens,
            chars=chars,
            chars_limit=budget.max_chars,
            bytes_limit=budget.max_bytes,
            estimated=estimated,
            encoding=encoding,
            level="L0",
            soft=soft,
            compact=compact,
        )
        return usage, all_messages, total_tokens, chars, byte_size

    def hard_fits(total_tokens, chars, byte_size) -> bool:
        if total_tokens > budget.effective:
            return False
        if budget.max_chars is not None and chars > budget.max_chars:
            return False
        if budget.max_bytes is not None and byte_size > budget.max_bytes:
            return False
        return True

    baseline_tokens = measure(remaining, previous_text)[2]

    def finalize(
        *,
        projected: list[dict],
        level: str,
        ops: tuple[str, ...],
        usage: UsageReport,
        summary_json: dict | None,
        summary_text: str,
        archived: list[dict],
        dropped: frozenset[str],
        requires_commit: bool,
        exhausted: bool = False,
        reason_text: str = "",
        persisted_levels: tuple[str, ...] = (),
    ) -> ProjectionPlan:
        usage = _replace_level(usage, level)
        return ProjectionPlan(
            projected=projected,
            level=level,
            applied_ops=ops,
            usage=usage,
            summary_json=summary_json,
            summary_text=summary_text,
            summary_digest=fingerprint(summary_json) if summary_json else "",
            facts_digest=summary_facts_digest(summary_json),
            archived=tuple(archived),
            dropped_ids=dropped,
            requires_commit=requires_commit,
            expected_revision=head.revision,
            revision=head.revision + 1 if requires_commit else head.revision,
            exhausted=exhausted,
            integrity_missing=tuple(pairing_errors(projected)),
            reason=reason_text or reason,
            dynamic_fingerprint=dynamic_fingerprint,
            pinned_fingerprint=pinned_fingerprint,
            persisted_levels=persisted_levels,
            tokens_before=baseline_tokens,
        )

    def cleanup(messages_list: list[dict]) -> list[dict]:
        # Drop synthetic ledger messages only when they are regenerated; keep
        # them stable across projections inside the same admission otherwise.
        return list(messages_list)

    # ---- Explicit reset (L4) ------------------------------------------------
    if force == "reset":
        archived: list[dict] = []
        kept_ids: set[str] = set()
        last_user = next(
            (message for message in reversed(remaining) if message.get("role") == "user"), None
        )
        if last_user is not None:
            kept_ids.add(last_user["id"])
        archived = [message for message in remaining if message["id"] not in kept_ids]
        dropped = head.dropped_ids | {message["id"] for message in archived}
        summary_json = None
        if continuation is not None and continuation.summary:
            summary_json = normalize_summary(continuation.summary)
        if summary_json is None:
            summary_json = build_summary_v2(
                previous_summary,
                archived or remaining,
                revision=head.revision + 1,
                extra=summary_extra,
                user_messages=[m for m in remaining if m.get("role") == "user"],
            )
        else:
            summary_json = build_summary_v2(
                summary_json,
                [],
                revision=head.revision + 1,
                extra=summary_extra,
            )
        summary_text = render_summary(summary_json, max_chars=summary_char_policy(policy))
        reset_body = summary_text
        if continuation is not None:
            package_text = continuation.render_bounded(
                policy.pinned_facts_max_tokens,
                count_text=count_text,
            )
            if package_text.strip():
                reset_body = (
                    "Continuation package:\n"
                    + package_text
                    + "\n\nArchived context summary:\n"
                    + summary_text
                )
        history = [last_user] if last_user is not None else []
        usage, projected, total_tokens, chars, byte_size = measure(history, reset_body)
        ok = hard_fits(total_tokens, chars, byte_size)
        return finalize(
            projected=projected,
            level="L4",
            ops=("reset",),
            usage=usage,
            summary_json=summary_json,
            summary_text=reset_body,
            archived=archived,
            dropped=dropped,
            requires_commit=True,
            exhausted=not ok,
            reason_text=reason or "operator_reset",
            persisted_levels=("L4",),
        )

    # ---- Explicit soft compaction (forced L3) -------------------------------
    if force == "soft":
        archived_turns: list[dict] = []
        turns = split_turns(remaining)
        complete = [turn for turn in turns if turn.complete]
        keep = policy.keep_recent_turns
        eligible = complete[:-keep] if keep > 0 else complete
        archived_ids: set[str] = set()
        for turn in eligible:
            for message in turn.messages:
                archived_turns.append(message)
                archived_ids.add(message["id"])
        kept = [message for message in remaining if message["id"] not in archived_ids]
        summary_json = build_summary_v2(
            previous_summary,
            archived_turns,
            revision=head.revision + 1,
            extra=summary_extra,
            user_messages=[m for m in remaining if m.get("role") == "user"],
        )
        summary_text = render_summary(summary_json, max_chars=summary_char_cap)
        ops: list[str] = ["archive"]
        # Within the retained tail, L1/L2 remain request-only transformations.
        usage, projected, total_tokens, chars, byte_size = measure(kept, summary_text)
        if not hard_fits(total_tokens, chars, byte_size):
            skeleton = apply_skeleton(kept, policy)
            usage, projected, total_tokens, chars, byte_size = measure(skeleton, summary_text)
            if skeleton != kept:
                ops.append("skeleton")
            if not hard_fits(total_tokens, chars, byte_size):
                ledger = apply_ledger(kept, policy)
                usage, projected, total_tokens, chars, byte_size = measure(ledger, summary_text)
                if ledger != kept:
                    ops.append("ledger")
            if not hard_fits(total_tokens, chars, byte_size):
                strongest = apply_ledger(kept, policy, keep_recent=1)
                usage, projected, total_tokens, chars, byte_size = measure(strongest, summary_text)
                ops.append("ledger_strong")
        ok = hard_fits(total_tokens, chars, byte_size)
        missing = list(pairing_errors(projected))
        if ok:
            missing.extend(check_summary_integrity(summary_json, archived_turns))
        return finalize(
            projected=projected,
            level="L3",
            ops=tuple(ops),
            usage=usage,
            summary_json=summary_json,
            summary_text=summary_text,
            archived=archived_turns,
            dropped=head.dropped_ids | archived_ids,
            requires_commit=True,
            exhausted=not ok,
            reason_text=reason or "operator_soft",
            persisted_levels=("L3",),
        )

    # ---- Normal progressive ladder ------------------------------------------
    usage, projected, total_tokens, chars, byte_size = measure(remaining, previous_text)
    if baseline_tokens == 0:
        baseline_tokens = total_tokens
    if hard_fits(total_tokens, chars, byte_size) and total_tokens <= soft:
        if not pairing_errors(projected):
            return finalize(
                projected=projected,
                level="L0",
                ops=(),
                usage=usage,
                summary_json=previous_summary,
                summary_text=previous_text,
                archived=[],
                dropped=head.dropped_ids,
                requires_commit=False,
            )

    best_plan: ProjectionPlan | None = None

    def consider(candidate_messages, summary_text, summary_json, level, ops):
        nonlocal best_plan
        usage, projected, total_tokens, chars, byte_size = measure(candidate_messages, summary_text)
        if not hard_fits(total_tokens, chars, byte_size):
            return None, False
        if pairing_errors(projected):
            return None, False
        if total_tokens <= compact:
            return (
                finalize(
                    projected=projected,
                    level=level,
                    ops=ops,
                    usage=usage,
                    summary_json=summary_json,
                    summary_text=summary_text,
                    archived=[],
                    dropped=head.dropped_ids,
                    requires_commit=False,
                ),
                True,
            )
        candidate_plan = finalize(
            projected=projected,
            level=level,
            ops=ops,
            usage=usage,
            summary_json=summary_json,
            summary_text=summary_text,
            archived=[],
            dropped=head.dropped_ids,
            requires_commit=False,
        )
        if best_plan is None or total_tokens < best_plan.usage.projected_total_tokens:
            best_plan = candidate_plan
        return None, False

    # L1 skeleton
    skeleton = apply_skeleton(remaining, policy)
    if skeleton != remaining:
        done, stop = consider(skeleton, previous_text, previous_summary, "L1", ("skeleton",))
        if done is not None:
            return done
        if stop:
            return best_plan  # type: ignore[return-value]

    # L2 evidence ledger
    ledger = apply_ledger(remaining, policy, keep_recent=policy.keep_recent_tool_outputs)
    if ledger != remaining:
        done, stop = consider(ledger, previous_text, previous_summary, "L2", ("ledger",))
        if done is not None:
            return done
        if stop:
            return best_plan  # type: ignore[return-value]

    # L3 whole-turn archive
    turns = split_turns(remaining)
    complete = [turn for turn in turns if turn.complete]
    keep_turns = policy.keep_recent_turns
    eligible = list(complete[:-keep_turns] if keep_turns > 0 else complete)
    archived: list[dict] = []
    archived_ids: set[str] = set()
    summary_json = previous_summary
    summary_text = previous_text
    ops_list: list[str] = []
    result_plan: ProjectionPlan | None = None
    while True:
        kept = [message for message in remaining if message["id"] not in archived_ids]
        compressed, used_ops = _compress_working(kept, policy)
        usage, projected, total_tokens, chars, byte_size = measure(compressed, summary_text)
        fits_now = hard_fits(total_tokens, chars, byte_size)
        if fits_now and (total_tokens <= compact or not eligible):
            if used_ops and "skeleton" in used_ops:
                ops_list = list(used_ops)
            summary_digest = fingerprint(summary_json) if summary_json else ""
            level = "L3" if archived else _level_for_ops(used_ops)
            require_commit = bool(archived) or head.revision > 0 and force == "soft"
            missing = list(pairing_errors(projected))
            if archived and summary_json is not None:
                missing.extend(check_summary_integrity(summary_json, archived))
            result_plan = finalize(
                projected=projected,
                level=level,
                ops=tuple(dict.fromkeys([*ops_list, *used_ops])),
                usage=usage,
                summary_json=summary_json,
                summary_text=summary_text,
                archived=list(archived),
                dropped=head.dropped_ids | archived_ids,
                requires_commit=require_commit,
                exhausted=False,
                reason_text=reason if reason else ("compact_ratio" if archived else ""),
                persisted_levels=("L3",) if archived else (),
            )
            if archived and summary_digest == "":
                result_plan = result_plan
            break
        if not eligible:
            # Explicit reset or targeted job hand-off can rescue an overflow;
            # otherwise a budget overflow is surfaced to the caller.
            if continuation is not None and not archived and not fits_now:
                return plan_projection(
                    policy=policy,
                    messages=messages,
                    head=HeadView(
                        dropped_ids=head.dropped_ids,
                        revision=head.revision,
                        summary=head.summary,
                        summary_json=head.summary_json,
                    ),
                    prompt_tokens=prompt_tokens,
                    tools_tokens=tools_tokens,
                    prompt_chars=prompt_chars,
                    tools_chars=tools_chars,
                    prompt_bytes=prompt_bytes,
                    tools_bytes=tools_bytes,
                    pinned_blocks=pinned_blocks,
                    continuation=continuation,
                    window_tokens=window_tokens,
                    output_reserve_tokens=output_reserve_tokens,
                    count_text=count_text,
                    count_messages=count_messages,
                    max_context_bytes=max_context_bytes,
                    max_tokens_override=max_tokens_override,
                    force="reset",
                    reason=reason or "overflow_continuation",
                    summary_extra=summary_extra,
                    estimated=estimated,
                    encoding=encoding,
                )
            if fits_now and best_plan is not None:
                result_plan = best_plan
            else:
                if not fits_now:
                    strongest = apply_ledger(kept, policy, keep_recent=1)
                    usage2, projected2, t2, c2, b2 = measure(strongest, summary_text)
                    if hard_fits(t2, c2, b2) and not pairing_errors(projected2):
                        compressed, usage, projected, total_tokens, chars, byte_size = (
                            strongest,
                            usage2,
                            projected2,
                            t2,
                            c2,
                            b2,
                        )
                        fits_now = True
                level = "L3" if archived else "L2"
                missing = list(pairing_errors(projected))
                result_plan = finalize(
                    projected=projected,
                    level=level if fits_now else (level or "L2"),
                    ops=tuple(dict.fromkeys([*ops_list, *used_ops, "overflow"])),
                    usage=usage,
                    summary_json=summary_json,
                    summary_text=summary_text,
                    archived=list(archived),
                    dropped=head.dropped_ids | archived_ids,
                    requires_commit=bool(archived),
                    exhausted=not fits_now,
                    reason_text=reason or "overflow",
                    persisted_levels=("L3",) if archived else (),
                )
            break
        turn = eligible.pop(0)
        for message in turn.messages:
            archived.append(message)
            archived_ids.add(message["id"])
        if summary_json is None:
            summary_json = build_summary_v2(
                previous_summary,
                archived,
                revision=head.revision + 1,
                extra=summary_extra,
                user_messages=[m for m in remaining if m.get("role") == "user"],
            )
        else:
            summary_json = build_summary_v2(
                summary_json,
                turn.messages,
                revision=head.revision + 1,
                extra=summary_extra,
            )
        summary_text = render_summary(summary_json, max_chars=summary_char_cap)
        ops_list = ["archive"]
    if result_plan is None:
        # Defensive fallback: should be unreachable.
        result_plan = finalize(
            projected=projected,
            level="L2",
            ops=("overflow",),
            usage=usage,
            summary_json=summary_json,
            summary_text=summary_text,
            archived=list(archived),
            dropped=head.dropped_ids | archived_ids,
            requires_commit=bool(archived),
            exhausted=True,
            reason_text=reason or "overflow",
        )
    missing = list(result_plan.integrity_missing)
    if archived and summary_json is not None and result_plan.exhausted is False:
        missing.extend(check_summary_integrity(summary_json, archived))
    if missing:
        raise DomainError("context_integrity_failed", "missing: " + ", ".join(sorted(set(missing))))
    return result_plan


def _replace_level(usage: UsageReport, level: str) -> UsageReport:
    return UsageReport(**{**usage.__dict__, "level": level})


def _level_for_ops(ops: tuple[str, ...]) -> str:
    if "ledger" in ops:
        return "L2"
    if "skeleton" in ops:
        return "L1"
    return "L0"


def _compress_working(
    messages: list[dict], policy: ContextPolicy
) -> tuple[list[dict], tuple[str, ...]]:
    """Best deterministic compression of retained (working) messages."""
    ops: list[str] = []
    current = messages
    skeleton = apply_skeleton(current, policy)
    if skeleton != current:
        current = skeleton
        ops.append("skeleton")
    ledger = apply_ledger(current, policy, keep_recent=policy.keep_recent_tool_outputs)
    if ledger != current:
        current = ledger
        ops.append("ledger")
    return current, tuple(ops)


def summary_char_policy(policy: ContextPolicy) -> int:
    return max(200, policy.summary_max_tokens * 4)


def extract_terms(question: str | None, terms: list[str] | None) -> list[str]:
    """Deterministic query term extraction shared by context_pack."""
    found: list[str] = []
    for term in terms or []:
        if isinstance(term, str) and term.strip():
            found.append(term.strip()[:64])
    if question:
        text = question[:2000]
        for match in IDENTIFIER.findall(text):
            found.append(match)
        for match in CJK_RUN.findall(text):
            found.append(match)
    counts: dict[str, int] = {}
    for term in found:
        if term.lower() in STOP_WORDS:
            continue
        counts[term] = counts.get(term, 0) + 1
    ordered = sorted(counts, key=lambda item: (-counts[item], -len(item), item))
    result: list[str] = []
    seen = set()
    for term in ordered:
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(term)
        if len(result) >= 12:
            break
    return result
