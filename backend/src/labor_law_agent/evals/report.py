"""Turns scored answers into a summary, a Markdown report and the blind hand-check sheet."""

from __future__ import annotations

import csv
import io
from collections.abc import Callable, Iterable
from statistics import mean

from pydantic import BaseModel

from labor_law_agent.evals.agent_run import AgentRun, TokenUsage
from labor_law_agent.evals.questions import EvalQuestion, QuestionType

METRICS = (
    "correctness",
    "groundedness",
    "retrieval_relevance",
    "expected_articles_cited",
    "calculator_inputs_correct",
    "award_amount_stated",
)
# USD per million tokens (input, output) on Bedrock `us.` profiles: list price plus the 10%
# regional premium, read 2026-12-27 from https://platform.claude.com/docs/en/about-claude/pricing.
USD_PER_MTOK: dict[str, tuple[float, float]] = {
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": (1.10, 5.50),
    "us.anthropic.claude-sonnet-4-6": (3.30, 16.50),
    "us.anthropic.claude-opus-4-6-v1": (5.50, 27.50),
}


class ScoredAnswer(BaseModel):
    question: EvalQuestion
    run: AgentRun | None = None  # None: the agent failed
    scores: dict[str, bool] = {}  # metric -> pass; a metric that does not apply is absent
    judge_reason: str = ""
    judge_usage: TokenUsage = TokenUsage()
    error: str = ""  # agent or judge failure


class Score(BaseModel):
    passed: int
    total: int


class EvalSummary(BaseModel):
    """Committed as ``evals/baseline.json`` for the baseline run."""

    model_id: str
    judge_model_id: str
    date: str
    questions: int
    errors: int
    scores: dict[str, dict[str, Score]]  # group -> metric -> score
    agent_cost_usd: float
    judge_cost_usd: float
    mean_model_seconds: float


def _cost(usages: Iterable[TokenUsage], model_id: str) -> float:
    input_price, output_price = USD_PER_MTOK[model_id]
    return sum(
        u.input_tokens * input_price + u.output_tokens * output_price for u in usages
    ) / 1_000_000


def summarize(
    answers: list[ScoredAnswer], *, model_id: str, judge_model_id: str, date: str
) -> EvalSummary:
    groups: dict[str, Callable[[EvalQuestion], bool]] = {"all": lambda q: True}
    for language in ("ar", "en"):
        groups[language] = lambda q, language=language: q.language == language  # type: ignore[misc]
    for type_ in QuestionType:
        groups[type_.value] = lambda q, type_=type_: q.type is type_  # type: ignore[misc]

    scores: dict[str, dict[str, Score]] = {}
    for group, belongs in groups.items():
        scores[group] = {}
        for metric in METRICS:
            passes = [
                a.scores[metric] for a in answers if belongs(a.question) and metric in a.scores
            ]
            if passes:
                scores[group][metric] = Score(passed=sum(passes), total=len(passes))
    runs = [a.run for a in answers if a.run is not None]
    return EvalSummary(
        model_id=model_id,
        judge_model_id=judge_model_id,
        date=date,
        questions=len(answers),
        errors=sum(bool(a.error) for a in answers),
        scores=scores,
        agent_cost_usd=_cost((r.usage for r in runs), model_id),
        judge_cost_usd=_cost((a.judge_usage for a in answers), judge_model_id),
        mean_model_seconds=mean(r.model_seconds for r in runs) if runs else 0.0,
    )


def _cell(score: Score | None, before: Score | None) -> str:
    if score is None:
        return "–"
    text = f"{score.passed}/{score.total}"
    if before is None:
        return text
    if before.total != score.total:
        return f"{text} (was {before.passed}/{before.total})"
    return f"{text} ({score.passed - before.passed:+d})"


def render_markdown(
    summary: EvalSummary, answers: list[ScoredAnswer], baseline: EvalSummary | None
) -> str:
    """``baseline``: shown as a change in passes per cell, whichever model produced it."""
    lines = [
        f"# Eval: `{summary.model_id}`",
        "",
        (
            f"{summary.questions} questions, single pass, {summary.date}. "
            f"Judge: `{summary.judge_model_id}`. Errors: {summary.errors}."
        ),
        "",
    ]
    if baseline is not None:
        lines += [f"Changes are against `{baseline.model_id}`, {baseline.date}.", ""]
    lines += [
        "| Group | " + " | ".join(m.replace("_", " ") for m in METRICS) + " |",
        "| --- |" + " --- |" * len(METRICS),
    ]
    for group, scores in summary.scores.items():
        before = baseline.scores.get(group, {}) if baseline else {}
        cells = [_cell(scores.get(m), before.get(m)) for m in METRICS]
        lines.append(f"| {group.replace('_', ' ')} | " + " | ".join(cells) + " |")
    lines += [
        "",
        (
            f"Agent cost ${summary.agent_cost_usd:.2f}, judge cost ${summary.judge_cost_usd:.2f}, "
            f"mean model time per answer {summary.mean_model_seconds:.1f} s."
        ),
        "",
        "## Failures",
        "",
    ]
    failures = [
        f"- `{a.question.id}`: "
        + (a.error or f"{', '.join(m for m, ok in a.scores.items() if not ok)}. {a.judge_reason}")
        for a in answers
        if a.error or not all(a.scores.values())
    ]
    return "\n".join(lines + (failures or ["None."])) + "\n"


HAND_CHECK_COLUMNS = ("id", "question", "reference_answer", "answer", "your_verdict")


def hand_check_csv(answers: list[ScoredAnswer]) -> str:
    """The owner's sheet: no judge verdicts, so they cannot influence the owner.

    Leaves out the calculator questions, whose amounts are already checked exactly.
    """
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(HAND_CHECK_COLUMNS)
    for a in answers:
        if a.question.type is not QuestionType.CALCULATOR and a.run is not None:
            writer.writerow(
                (a.question.id, "\n".join(a.question.turns), a.question.reference_answer,
                 a.run.answer, "")
            )
    return out.getvalue()


class JudgeAgreement(BaseModel):
    agreed: int
    checked: int
    disagreements: list[str]


def judge_agreement(hand_check: str, answers: list[ScoredAnswer]) -> JudgeAgreement:
    """Compares the filled-in sheet (``your_verdict``: correct/wrong) with the judge."""
    judged = {a.question.id: a.scores.get("correctness") for a in answers}
    agreed: list[str] = []
    disagreements: list[str] = []
    for row in csv.DictReader(io.StringIO(hand_check)):
        verdict = row["your_verdict"].strip().lower()
        if verdict not in ("correct", "wrong"):
            raise ValueError(f"{row['id']}: your_verdict must be 'correct' or 'wrong'")
        if judged[row["id"]] is None:
            continue  # the judge failed on this answer
        matches = judged[row["id"]] == (verdict == "correct")
        (agreed if matches else disagreements).append(row["id"])
    return JudgeAgreement(
        agreed=len(agreed), checked=len(agreed) + len(disagreements), disagreements=disagreements
    )
