"""Bounded inference, durable partial streams and normalized token accounting."""

import asyncio
import json

from sqlalchemy import case, func, literal_column, select

from deep_harness.domain.models import DomainError
from deep_harness.infrastructure import schema as s
from deep_harness.infrastructure.tokenizer import count_messages, count_tokens
from deep_harness.runtime.images import image_content, included_ids
from deep_harness.runtime.models import with_timeout
from deep_harness.server_config import number, setting


async def usage_totals(store, session_id, admission_id=None):
    usage = s.model_receipts.c.response["usage"]
    query = (
        select(
            func.coalesce(
                func.sum(case((s.model_receipts.c.kind == "main", 1), else_=0)), 0
            ).label("model_calls"),
            func.coalesce(func.sum(usage["input_tokens"].as_integer()), 0).label("input_tokens"),
            func.coalesce(func.sum(usage["output_tokens"].as_integer()), 0).label("output_tokens"),
            func.coalesce(func.sum(usage["total_tokens"].as_integer()), 0).label("total_tokens"),
            func.coalesce(func.max(usage["estimated"].as_boolean()), False).label(
                "contains_estimates"
            ),
        )
        .select_from(s.model_receipts)
        .join(s.admissions, s.admissions.c.id == s.model_receipts.c.admission_id)
        .where(s.admissions.c.session_id == session_id)
    )
    if admission_id is not None:
        query = query.where(s.model_receipts.c.admission_id == admission_id)
    async with store.engine.connect() as conn:
        totals = dict((await conn.execute(query)).mappings().one())
        totals["contains_estimates"] = bool(totals["contains_estimates"])
        return totals


async def last_call_tokens(store, session_id, admission_id=None):
    """Measured total tokens of the most recent exploration call.

    Every call resends the whole projected context, so the previous call's cost
    is a close lower bound for the next one. Budget guards reserve it *before*
    issuing the next call instead of learning about the overshoot after the
    tokens are already spent.
    """
    usage = s.model_receipts.c.response["usage"]
    query = (
        select(usage["total_tokens"].as_integer())
        .select_from(s.model_receipts)
        .join(s.admissions, s.admissions.c.id == s.model_receipts.c.admission_id)
        .where(
            s.admissions.c.session_id == session_id,
            s.model_receipts.c.kind == "main",
        )
        .order_by(literal_column("model_receipts.rowid").desc())
        .limit(1)
    )
    if admission_id is not None:
        query = query.where(s.model_receipts.c.admission_id == admission_id)
    async with store.engine.connect() as conn:
        return int(await conn.scalar(query) or 0)


def _model_from_runtime(runtime):
    """Best-effort model name for tokenizer selection, never required."""
    model = getattr(runtime, "model", None)
    identity = getattr(model, "identity", None)
    if isinstance(identity, dict):
        name = identity.get("name") or identity.get("model")
        if isinstance(name, str):
            return name
    name = getattr(model, "model", None) or getattr(model, "name", None)
    return name if isinstance(name, str) else None


def normalized_usage(response, prompt, messages, *, model=None):
    reported = response.get("usage") or {}
    if "input_tokens" in reported and "output_tokens" in reported:
        return {
            "input_tokens": reported["input_tokens"],
            "output_tokens": reported["output_tokens"],
            "total_tokens": reported.get(
                "total_tokens", reported["input_tokens"] + reported["output_tokens"]
            ),
            "estimated": False,
        }
    # Explicit estimate. tiktoken improves the count for known encodings; the
    # result is still reported as estimated because it is not provider billing.
    enabled = bool(setting("tokenizer.enabled"))
    configured = str(setting("tokenizer.encoding"))
    encoding = None if configured == "auto" else configured
    if enabled:
        inputs = count_tokens(prompt, model=model, encoding=encoding)["tokens"]
        inputs += count_messages(messages, model=model, encoding=encoding)["tokens"]
        content = response.get("content", "")
        content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        outputs = count_tokens(content, model=model, encoding=encoding)["tokens"]
    else:
        inputs = (
            len(prompt.encode("utf-8"))
            + len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
        ) // 3 + 1
        encoded = json.dumps(response.get("content", ""), ensure_ascii=False).encode("utf-8")
        outputs = len(encoded) // 3 + 1
    return {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "total_tokens": inputs + outputs,
        "estimated": True,
    }


def estimated_input(prompt, messages, *, model=None):
    if bool(setting("tokenizer.enabled")):
        configured = str(setting("tokenizer.encoding"))
        encoding = None if configured == "auto" else configured
        return count_tokens(prompt, model=model, encoding=encoding)["tokens"] + count_messages(
            messages, model=model, encoding=encoding
        )["tokens"]
    return (
        len(prompt.encode("utf-8")) + len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
    ) // 3 + 1


def _system_prompt(runtime):
    return getattr(runtime, "system_prompt", None) or runtime.session.prompt


class Inference:
    def __init__(self, runtime):
        self.runtime = runtime

    async def invoke(self, key, messages, *, enforce_budget=True):
        runtime = self.runtime
        prompt = _system_prompt(runtime)
        usage = await usage_totals(runtime.store, runtime.session.id, runtime.claim.admission.id)
        model_name = _model_from_runtime(runtime)
        projected = estimated_input(prompt, messages, model=model_name)
        if (
            enforce_budget
            and runtime.limits.max_run_tokens > 0
            and usage["total_tokens"] + projected >= runtime.limits.max_run_tokens
        ):
            raise DomainError("budget_exhausted", "Per-run token budget exhausted")
        image_turns = [
            (i, row["content"], row["image_ids"])
            for i, row in enumerate(messages)
            if row["role"] == "user" and row.get("image_ids")
        ]
        images = await image_content(runtime.artifacts, runtime.session.id, image_turns)
        event = {"id": key}
        if runtime.artifacts is not None:
            event["image_ids"] = included_ids(image_turns, images)
        async with runtime.store.transaction() as conn:
            await runtime.executions.assert_claim(conn, runtime.claim)
            await runtime.store.append_event(conn, runtime.session.id, "model.started", event)
        model_messages = [
            {**row, "content": images[i]} if i in images else row
            for i, row in enumerate(messages)
        ]
        if hasattr(runtime.model, "stream"):
            response = await with_timeout(
                self.stream(key, model_messages), runtime.model.request_timeout
            )
        else:
            response = await with_timeout(
                runtime.model.complete(prompt, model_messages, runtime.session.tools),
                runtime.model.request_timeout,
            )
        return {
            **response,
            "usage": normalized_usage(response, prompt, messages, model=model_name),
        }

    async def stream(self, key, messages):
        runtime = self.runtime
        pending = ""
        sequence = 0
        response = None
        clock = asyncio.get_running_loop().time
        last_publish = clock()
        prompt = _system_prompt(runtime)
        async for item in runtime.model.stream(prompt, messages, runtime.session.tools):
            if item["kind"] == "delta":
                pending += item["text"]
                now = clock()
                if pending and (
                    sequence == 0 or len(pending) >= number("execution.delta_batch_chars")
                    or now - last_publish >= 0.075
                ):
                    await self.delta(key, sequence, pending)
                    last_publish = now
                    sequence += 1
                    pending = ""
            elif item["kind"] == "result":
                response = item["response"]
        if pending:
            await self.delta(key, sequence, pending)
        if response is None:
            raise DomainError(
                "empty_model_stream", "Model stream ended without a complete response"
            )
        return response

    async def delta(self, key, sequence, text):
        runtime = self.runtime
        async with runtime.store.transaction() as conn:
            await runtime.executions.assert_claim(conn, runtime.claim)
            await runtime.store.append_event(
                conn,
                runtime.session.id,
                "model.delta",
                {
                    "id": f"{key}:delta:{sequence}",
                    "message_id": key,
                    "text": text,
                    "provisional": True,
                },
            )
