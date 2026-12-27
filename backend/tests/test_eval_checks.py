"""The deterministic checks."""

from __future__ import annotations

from typing import Any

import pytest

from labor_law_agent.calculator import EndOfServiceRequest
from labor_law_agent.evals.agent_run import AgentRun, TokenUsage
from labor_law_agent.evals.checks import (
    award_amount_stated,
    calculator_inputs_correct,
    expected_articles_cited,
)
from labor_law_agent.evals.questions import EvalQuestion

INPUTS: dict[str, Any] = {
    "last_monthly_wage": "6000",
    "start_date": "2020-03-01",
    "end_date": "2024-03-01",
    "reason": "resignation",
    "calendar": "gregorian",
}


def _question(articles: list[int], *, calculation: bool = False) -> EvalQuestion:
    return EvalQuestion.model_validate(
        {
            "id": "q",
            "type": "calculator" if calculation else "lookup",
            "language": "en",
            "turns": ["question"],
            "reference_answer": "reference",
            "expected_articles": articles,
            "expected_calculation": {**INPUTS, "amount_sar": "4000.00"} if calculation else None,
        }
    )


def _run(answer: str = "", requests: list[EndOfServiceRequest] | None = None) -> AgentRun:
    return AgentRun(
        answer=answer,
        retrieved_articles=[],
        calculator_requests=requests or [],
        calculator_results=[],
        usage=TokenUsage(),
        latency_seconds=0,
    )


@pytest.mark.parametrize(
    ("articles", "answer", "expected"),
    [
        ([84, 85], "See Article 84 and Article 85.", True),
        ([84], "حسب المادة 84 من النظام", True),
        ([84], "حسب المادة ٨٤ من النظام", True),
        ([84, 85], "See Article 84.", False),
        ([], "See Article 84.", None),
    ],
)
def test_expected_articles_cited(articles: list[int], answer: str, expected: bool | None) -> None:
    assert expected_articles_cited(_question(articles), _run(answer)) is expected


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("The award is SAR 4,000.", True),
        ("The award is 4000.00 SAR", True),
        ("المكافأة ٤٬٠٠٠ ريال", True),
        ("المكافأة ٤،٠٠٠ ريال", True),
        ("The award is SAR 12,000.", False),
    ],
)
def test_award_amount_stated(answer: str, expected: bool) -> None:
    assert award_amount_stated(_question([], calculation=True), _run(answer)) is expected


@pytest.mark.parametrize(
    ("calls", "expected"),
    [
        ([INPUTS], True),
        ([{**INPUTS, "reason": "employer_termination"}], False),
        ([], False),
    ],
)
def test_calculator_inputs_correct(calls: list[dict[str, Any]], expected: bool) -> None:
    run = _run(requests=[EndOfServiceRequest.model_validate(c) for c in calls])

    assert calculator_inputs_correct(_question([], calculation=True), run) is expected


def test_calculation_checks_do_not_apply_without_an_expected_calculation() -> None:
    assert award_amount_stated(_question([]), _run("4000")) is None
    assert calculator_inputs_correct(_question([]), _run()) is None
