"""Context kernel runtime adapters: token accounting, observations and summaries.

Pure projection planning lives in ``domain/context_policy.py``. This module
supplies the runtime-owned pieces: conservative token accounting over the
shared tokenizer, a derived observation index over current messages, and the
Summary V2 builder (deterministic extractive by default, optional bounded
hybrid completion with cached receipts).
"""

from __future__ import annotations

from dataclasses import dataclass

from deep_harness.domain.context_policy import (
    ContextPolicy,
    HeadView,
    PinnedBlock,
    ProjectionPlan,
    build_summary_v2,
    canonical_json,
    check_summary_integrity,
    normalize_summary,
    plan_projection,
    render_summary,
    summary_facts_digest,
)
from deep_harness.domain.identity import fingerprint
from deep_harness.infrastructure.tokenizer import count_messages, count_tokens
from deep_harness.server_config import setting

_FALLBACK_BYTES_PER_TOKEN = 3.5


class TokenAccountant:
    """Uniform, conservative token estimates shared by both runtimes."""

    def __init__(
        self,
        policy: ContextPolicy | None = None,
        *,
        model: str | None = None,
        encoding: str | None = None,
    ):
        self.policy = policy or ContextPolicy()
        self.model = model
        configured = setting("tokenizer.encoding")
        self.encoding = encoding or (None if str(configured) == "auto" else str(configured))
        self.enabled = bool(setting("tokenizer.enabled"))

    def _detail(self, value: int, exact: bool, encoding: str | None) -> dict:
        if not exact:
            margin = max(1.0, self.policy.estimated_safety_margin)
            value = max(1, int(value * margin) + (1 if value else 0))
        return {"tokens": int(value), "exact": bool(exact), "encoding": encoding}

    def count_text_detail(self, text: str) -> dict:
        if not self.enabled:
            size = len(text.encode("utf-8"))
            return self._detail(int(size / _FALLBACK_BYTES_PER_TOKEN) + 1, False, None)
        result = count_tokens(text, model=self.model, encoding=self.encoding)
        return self._detail(result["tokens"], result["exact"], result["encoding"])

    def count_text(self, text: str) -> int:
        return self.count_text_detail(text)["tokens"]

    def count_messages_detail(self, messages: list[dict]) -> dict:
        if not self.enabled:
            total = 0
            for message in messages:
                content = message.get("content", "")
                if not isinstance(content, str):
                    content = canonical_json(content)
                total += int(len(content.encode("utf-8")) / _FALLBACK_BYTES_PER_TOKEN) + 5
            return self._detail(total or 1, False, None)
        result = count_messages(messages, model=self.model, encoding=self.encoding)
        return self._detail(result["tokens"], result["exact"], result["encoding"])

    def count_messages(self, messages: list[dict]) -> int:
        return self.count_messages_detail(messages)["tokens"]


@dataclass(frozen=True)
class Observation:
    files_read: dict
    files_changed: dict
    commands: tuple
    approvals: tuple


class ObservationIndex:
    """Derived view of files, commands and approvals observed in a run.

    The index is not authoritative: every entry re-derives from persisted
    messages and receipts on demand. It feeds pinned observed-file hints,
    duplicate-read detection and summary/integrity checks.
    """

    def __init__(self, observation: Observation):
        self.observation = observation

    @classmethod
    def from_messages(cls, messages: list[dict]) -> ObservationIndex:
        from deep_harness.domain.context_policy import extract_message_facts

        facts = extract_message_facts(messages)
        files_read = {row["path"]: row for row in facts["files_read"]}
        files_changed = {row["path"]: row for row in facts["files_changed"]}
        return cls(
            Observation(
                files_read=files_read,
                files_changed=files_changed,
                commands=tuple(facts["commands"]),
                approvals=(),
            )
        )

    def pinned_blocks(self, *, max_tokens: int = 300) -> list[PinnedBlock]:
        if not self.observation.files_read:
            return []
        rows = []
        for path in sorted(self.observation.files_read):
            row = self.observation.files_read[path]
            ranges = ", ".join(f"{start}-{end}" for start, end in (row.get("ranges") or [])[:3])
            sha = str(row.get("sha256_prefix") or "")[:12]
            rows.append(
                f"{path}{' (' + ranges + ')' if ranges else ''}{' sha:' + sha if sha else ''}"
            )
        budget_chars = max(120, max_tokens * 4)
        text = "Observed files (already read; re-read only if content or range needed):\n"
        for row in rows:
            line = f"- {row}\n"
            if len(text) + len(line) > budget_chars:
                text += "- [more observed files omitted]\n"
                break
            text += line
        block = PinnedBlock(kind="observed_files", content=text.rstrip())
        return [block]

    def duplicate_read(self, path: str, start: int, end: int, sha256: str | None) -> dict | None:
        row = self.observation.files_read.get(path)
        if not row:
            return None
        recorded_sha = str(row.get("sha256_prefix") or "")
        if sha256 and recorded_sha and not sha256.startswith(recorded_sha):
            return {
                "duplicate_read": False,
                "changed_since_last_read": True,
                "previous_sha256": recorded_sha,
            }
        ranges = [tuple(item) for item in row.get("ranges") or []]
        if ranges and not any(a <= start and end <= b for a, b in ranges):
            return {
                "duplicate_read": False,
                "changed_since_last_read": False,
                "previously_read": {
                    "path": path,
                    "ranges": [list(item) for item in ranges],
                    "sha256_prefix": recorded_sha,
                },
            }
        return {
            "duplicate_read": True,
            "guidance": "该范围已读且未变更，可直接引用已有内容",
            "previously_read": {
                "path": path,
                "ranges": [list(item) for item in ranges],
                "sha256_prefix": recorded_sha,
            },
        }


class SummaryV2Builder:
    """Builds deterministic Summary V2; optional hybrid refinement is injected."""

    def __init__(self, policy: ContextPolicy):
        self.policy = policy

    def build(
        self,
        previous: dict | None,
        archived: list[dict],
        *,
        revision: int,
        extra: dict | None = None,
        user_messages: list[dict] | None = None,
    ) -> dict:
        summary = build_summary_v2(
            previous,
            archived,
            revision=revision,
            extra=extra,
            user_messages=user_messages,
        )
        return normalize_summary(summary)

    def render(self, summary: dict | None) -> str:
        if not summary:
            return ""
        return render_summary(summary, max_chars=max(200, self.policy.summary_max_tokens * 4))

    def verify(self, summary: dict, archived: list[dict]) -> list[str]:
        return check_summary_integrity(summary, archived)

    def digest(self, summary: dict | None) -> str:
        return fingerprint(summary) if summary else ""

    def facts_digest(self, summary: dict | None) -> str:
        return summary_facts_digest(summary)


class ProjectionEngine:
    """Thin synchronous facade over ``plan_projection`` with accounting."""

    def __init__(
        self,
        policy: ContextPolicy,
        accountant: TokenAccountant | None = None,
        *,
        model_name: str | None = None,
    ):
        self.policy = policy
        self.accountant = accountant or TokenAccountant(policy, model=model_name)
        self.summary_builder = SummaryV2Builder(policy)

    def plan(
        self,
        *,
        prompt: str,
        tools: list[dict] | tuple[dict, ...],
        messages: list[dict],
        head: HeadView | None,
        prompt_tokens: int,
        tools_tokens: int,
        prompt_chars: int,
        tools_chars: int,
        prompt_bytes: int,
        tools_bytes: int,
        pinned_blocks: list[PinnedBlock],
        continuation=None,
        window_tokens: int = 32768,
        output_reserve_tokens: int = 0,
        max_context_bytes: int | None = None,
        max_tokens_override: int | None = None,
        force: str | None = None,
        reason: str = "",
        summary_extra: dict | None = None,
    ) -> ProjectionPlan:
        detail = (
            self.accountant.count_messages_detail(messages[:1])
            if messages
            else {
                "exact": True,
                "encoding": None,
            }
        )
        estimated = not bool(detail.get("exact"))
        return plan_projection(
            policy=self.policy,
            messages=messages,
            head=head,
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
            count_text=self.accountant.count_text,
            count_messages=self.accountant.count_messages,
            max_context_bytes=max_context_bytes,
            max_tokens_override=max_tokens_override,
            force=force,
            reason=reason,
            summary_extra=summary_extra,
            estimated=estimated,
            encoding=detail.get("encoding"),
        )
