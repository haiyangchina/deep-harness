"""LLM-as-Judge evaluation: deterministic, sampled and versioned."""

import pytest

from deep_harness.application.evaluation import (
    PROMPT_VERSION,
    CalibrationRecord,
    JudgeService,
    SamplingPolicy,
    agreement_rate,
)
from deep_harness.domain.evaluation import (
    JudgeRequest,
    Rubric,
    RubricCriterion,
    RunMetrics,
    weighted_score,
)
from deep_harness.domain.models import DomainError


class FakeJudge:
    def __init__(self, content):
        self.content = content
        self.prompts = []

    async def complete(self, prompt, messages, tools):
        self.prompts.append(prompt)
        return {"content": self.content}


RUBRIC = Rubric(
    version="r1",
    criteria=(
        RubricCriterion("correctness", "Is the answer correct", 2.0),
        RubricCriterion("efficiency", "Were tools used efficiently", 1.0),
    ),
)


def request():
    return JudgeRequest(
        goal="Fix bug",
        answer="Patched",
        evidence=("tests pass",),
        metrics=RunMetrics(model_calls=3, tool_calls=5, input_tokens=1000),
        rubric=RUBRIC,
    )


async def test_judge_parses_verdict_and_scores():
    model = FakeJudge(
        '{"verdict":"pass","scores":{"correctness":1,"efficiency":0.5},"rationale":"ok"}'
    )
    service = JudgeService(model, rubric=RUBRIC)
    result = await service.judge(request(), forced=True)
    assert result.verdict == "pass"
    assert result.scores["efficiency"] == 0.5
    assert result.rubric_version == "r1"
    assert result.prompt_version == PROMPT_VERSION
    assert "Rubric version: r1" in model.prompts[0]
    assert "tool_calls: 5" in model.prompts[0]


async def test_sampling_skips_when_not_selected():
    model = FakeJudge('{"verdict":"pass"}')
    service = JudgeService(model, rubric=RUBRIC, policy=SamplingPolicy(rate=0.1))
    assert await service.judge(request(), random_value=0.9) is None
    assert model.prompts == []


async def test_judge_accepts_fenced_json():
    model = FakeJudge('```json\n{"verdict":"fail","scores":{},"rationale":"bad"}\n```')
    result = await JudgeService(model, rubric=RUBRIC).judge(request(), forced=True)
    assert result.verdict == "fail"


async def test_invalid_judge_output_is_rejected():
    model = FakeJudge("not json")
    with pytest.raises(DomainError):
        await JudgeService(model, rubric=RUBRIC).judge(request(), forced=True)


def test_weighted_score_is_conservative():
    from deep_harness.domain.evaluation import JudgeResult

    result = JudgeResult(verdict="pass", scores={"correctness": 1.0})
    # correctness weight 2 of total 3; missing efficiency counts zero
    assert weighted_score(result, RUBRIC) == pytest.approx(2 / 3)


def test_rubric_validation():
    with pytest.raises(DomainError):
        Rubric(version="r", criteria=())
    with pytest.raises(DomainError):
        Rubric(version="r", criteria=(RubricCriterion("a", "A"), RubricCriterion("a", "B")))


def test_calibration_tracks_agreement():
    records = [
        CalibrationRecord("r1", "pass", "pass"),
        CalibrationRecord("r1", "fail", "pass"),
    ]
    assert agreement_rate(records) == 0.5
    assert agreement_rate([]) == 0.0
