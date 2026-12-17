"""LLM-as-Judge orchestration with sampling, versioning and calibration.

The judge model is a port: offline tests use a deterministic stub, and live
evaluation can inject any model with ``complete(prompt, messages, tools)``.
Judgement never mutates sessions; results are returned for the caller to store.
"""

import json
from dataclasses import dataclass

from deep_harness.domain.evaluation import (
    JudgeRequest,
    JudgeResult,
    Rubric,
    Verdict,
    weighted_score,
)
from deep_harness.domain.models import DomainError

PROMPT_VERSION = "judge-prompt-1.0"


@dataclass(frozen=True)
class SamplingPolicy:
    """Evaluate a fraction of traffic; always evaluate forced requests."""

    rate: float = 0.15

    def __post_init__(self):
        if not 0.0 <= self.rate <= 1.0:
            raise DomainError("sampling_invalid", "Sampling rate must be between 0 and 1")

    def should_sample(self, *, forced=False, random_value=0.5) -> bool:
        return forced or random_value < self.rate


class JudgeService:
    def __init__(self, model, *, rubric: Rubric, policy: SamplingPolicy | None = None):
        self.model = model
        self.rubric = rubric
        self.policy = policy or SamplingPolicy()

    async def judge(self, request: JudgeRequest, *, forced=False, random_value=0.5):
        if not self.policy.should_sample(forced=forced, random_value=random_value):
            return None
        prompt = f"You are an impartial evaluator.\n\n{request.render()}"
        response = await self.model.complete(prompt, [], ())
        content = (
            response.get("content")
            if isinstance(response, dict)
            else getattr(response, "content", None)
        )
        parsed = _parse_judge(content)
        result = JudgeResult(
            verdict=parsed["verdict"],
            scores={str(k): float(v) for k, v in parsed.get("scores", {}).items()},
            rationale=str(parsed.get("rationale", "")),
            rubric_version=self.rubric.version,
            prompt_version=PROMPT_VERSION,
        )
        return result

    def score(self, result: JudgeResult) -> float:
        if result.rubric_version != self.rubric.version:
            raise DomainError("rubric_mismatch", "Judge result uses a different rubric version")
        return weighted_score(result, self.rubric)


def _parse_judge(content) -> dict:
    if not isinstance(content, str):
        raise DomainError("judge_format", "Judge did not return text")
    text = content.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1].strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DomainError("judge_format", "Judge response is not valid JSON") from exc
    if not isinstance(data, dict) or data.get("verdict") not in ("pass", "fail", "uncertain"):
        raise DomainError("judge_format", "Judge verdict is missing or invalid")
    scores = data.get("scores", {})
    if not isinstance(scores, dict):
        raise DomainError("judge_format", "Judge scores must be an object")
    return data


@dataclass(frozen=True)
class CalibrationRecord:
    """One human-vs-judge comparison for drift monitoring."""

    rubric_version: str
    judge_verdict: Verdict
    human_verdict: Verdict

    @property
    def agrees(self) -> bool:
        return self.judge_verdict == self.human_verdict


def agreement_rate(records: list[CalibrationRecord]) -> float:
    if not records:
        return 0.0
    return sum(1 for record in records if record.agrees) / len(records)
