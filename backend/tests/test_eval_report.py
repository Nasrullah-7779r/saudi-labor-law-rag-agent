"""Summary, Markdown report, hand-check sheet and judge agreement."""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest

from labor_law_agent.evals.agent_run import AgentRun, TokenUsage
from labor_law_agent.evals.questions import QuestionType, load_questions
from labor_law_agent.evals.report import (
    HAND_CHECK_COLUMNS,
    EvalSummary,
    Score,
    ScoredAnswer,
    hand_check_csv,
    judge_agreement,
    render_markdown,
    summarize,
)

MODEL = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
JUDGE = "us.anthropic.claude-opus-4-6-v1"
QUESTIONS = load_questions(Path(__file__).parents[1] / "evals" / "labor_law_questions.json")


def _answer(question_id: str, scores: dict[str, bool], **fields: object) -> ScoredAnswer:
    run = AgentRun(
        answer=f"answer to {question_id}",
        retrieved_articles=[],
        calculator_requests=[],
        calculator_results=[],
        usage=TokenUsage(input_tokens=1_000_000),
        latency_seconds=2,
    )
    question = next(q for q in QUESTIONS if q.id == question_id)
    return ScoredAnswer.model_validate(
        {"question": question, "run": run, "scores": scores, **fields}
    )


def _summary(answers: list[ScoredAnswer]) -> EvalSummary:
    return summarize(answers, model_id=MODEL, judge_model_id=JUDGE, date="2026-12-27")


ANSWERS = [
    _answer("lookup-probation-ar", {"correctness": True, "groundedness": True}),
    _answer("lookup-sick-leave-en", {"correctness": False}),
    _answer("calc-termination-en", {"correctness": True, "award_amount_stated": False}),
]


def test_summarize_groups_and_counts_only_applicable_metrics() -> None:
    summary = _summary(ANSWERS)

    assert summary.scores["all"]["correctness"] == Score(passed=2, total=3)
    assert summary.scores["en"]["correctness"] == Score(passed=1, total=2)
    assert summary.scores["ar"] == {
        "correctness": Score(passed=1, total=1),
        "groundedness": Score(passed=1, total=1),
    }
    assert summary.scores["lookup"]["correctness"] == Score(passed=1, total=2)
    assert summary.scores["calculator"]["award_amount_stated"] == Score(passed=0, total=1)
    assert summary.scores["follow_up"] == {}
    assert "retrieval_relevance" not in summary.scores["all"]
    assert (summary.questions, summary.errors) == (3, 0)
    assert summary.agent_cost_usd == pytest.approx(3.3)


def test_markdown_shows_changes_against_the_baseline() -> None:
    baseline = _summary(ANSWERS)
    baseline.scores["all"] = {
        "correctness": Score(passed=1, total=3),
        "groundedness": Score(passed=1, total=2),
        "award_amount_stated": Score(passed=0, total=1),
    }

    report = render_markdown(_summary(ANSWERS), ANSWERS, baseline)

    row = next(line for line in report.splitlines() if line.startswith("| all |"))
    assert "2/3 (+1)" in row
    assert "1/1 (was 1/2)" in row
    assert "0/1 (+0)" in row


def test_hand_check_sheet_is_blind_and_skips_calculator_questions() -> None:
    answers = [
        _answer(q.id, {"correctness": False}, judge_reason="SECRET-JUDGE-REASON")
        for q in QUESTIONS
    ]

    sheet = hand_check_csv(answers)
    rows = list(csv.DictReader(io.StringIO(sheet)))

    assert len(rows) == 15
    assert tuple(rows[0]) == HAND_CHECK_COLUMNS
    assert {r["your_verdict"] for r in rows} == {""}
    assert "SECRET-JUDGE-REASON" not in sheet
    calculator_ids = {q.id for q in QUESTIONS if q.type is QuestionType.CALCULATOR}
    assert not calculator_ids & {r["id"] for r in rows}


def _filled(answers: list[ScoredAnswer], verdicts: list[str]) -> str:
    rows = list(csv.DictReader(io.StringIO(hand_check_csv(answers))))
    out = io.StringIO()
    writer = csv.DictWriter(out, HAND_CHECK_COLUMNS)
    writer.writeheader()
    writer.writerows({**r, "your_verdict": v} for r, v in zip(rows, verdicts, strict=True))
    return out.getvalue()


def test_judge_agreement_counts_and_skips_unjudged_answers() -> None:
    answers = [
        _answer("lookup-probation-ar", {"correctness": True}),
        _answer("lookup-sick-leave-en", {"correctness": False}),
        _answer("lookup-overtime-ar", {"correctness": True}),
        _answer("multi-no-notice-en", {}),
    ]

    result = judge_agreement(_filled(answers, [" Correct ", "wrong", "wrong", "correct"]), answers)

    assert (result.agreed, result.checked) == (2, 3)
    assert result.disagreements == ["lookup-overtime-ar"]


def test_judge_agreement_rejects_an_empty_verdict() -> None:
    answers = [_answer("lookup-probation-ar", {"correctness": True})]

    with pytest.raises(ValueError, match="lookup-probation-ar"):
        judge_agreement(hand_check_csv(answers), answers)
