"""Runs the questions as a LangSmith experiment and collects the scored answers.

Docs (langsmith 0.14): ``Client.aevaluate(target, data=, evaluators=, max_concurrency=)``
(https://docs.langchain.com/langsmith/evaluation-async); one evaluator may return several scores as
``EvaluationResults`` (https://docs.langchain.com/langsmith/multiple-scores).
"""

from __future__ import annotations

import uuid
from typing import Any

from langchain_core.language_models import BaseChatModel
from langgraph.graph.state import CompiledStateGraph
from langsmith import Client
from langsmith.evaluation import EvaluationResult, EvaluationResults
from langsmith.schemas import Example, ExampleCreate, ExampleUpdate, Run

from labor_law_agent.evals.agent_run import run_agent
from labor_law_agent.evals.checks import (
    award_amount_stated,
    calculator_inputs_correct,
    expected_articles_cited,
)
from labor_law_agent.evals.judge import judge_answer
from labor_law_agent.evals.questions import EvalQuestion
from labor_law_agent.evals.report import ScoredAnswer

DATASET_NAME = "saudi-labor-law-questions"
# Requests per minute are limited on the models themselves (see ``__main__``).
MAX_CONCURRENT_QUESTIONS = 3


def sync_dataset(client: Client, questions: list[EvalQuestion]) -> list[uuid.UUID]:
    """Creates or updates one LangSmith example per question; the repo file is the source.

    Returns the example ids. Examples of questions removed from the file are left alone.
    """
    if client.has_dataset(dataset_name=DATASET_NAME):
        dataset = client.read_dataset(dataset_name=DATASET_NAME)
    else:
        dataset = client.create_dataset(DATASET_NAME)
    existing = {e.id for e in client.list_examples(dataset_id=dataset.id)}
    creates: list[ExampleCreate | dict[str, Any]] = []
    updates: list[ExampleUpdate | dict[str, Any]] = []
    ids: list[uuid.UUID] = []
    for q in questions:
        example_id = uuid.uuid5(dataset.id, q.id)
        ids.append(example_id)
        inputs = {"question_id": q.id, "turns": q.turns}
        reference = q.model_dump(
            mode="json", include={"reference_answer", "expected_articles", "expected_calculation"}
        )
        metadata = {"type": q.type.value, "language": q.language}
        if example_id in existing:
            updates.append(
                {"id": example_id, "inputs": inputs, "outputs": reference, "metadata": metadata}
            )
        else:
            creates.append(
                {"id": example_id, "inputs": inputs, "outputs": reference, "metadata": metadata}
            )
    if creates:
        client.create_examples(dataset_id=dataset.id, examples=creates)
    if updates:
        client.update_examples(dataset_id=dataset.id, updates=updates)
    return ids


async def run_experiment(
    client: Client,
    agent: CompiledStateGraph[Any],
    judge_model: BaseChatModel,
    questions: list[EvalQuestion],
    *,
    model_id: str,
    judge_model_id: str,
) -> list[ScoredAnswer]:
    """Scored answers in the order of ``questions``. One failed question does not stop the rest."""
    answers = {q.id: ScoredAnswer(question=q) for q in questions}

    async def target(inputs: dict[str, Any]) -> dict[str, Any]:
        scored = answers[inputs["question_id"]]
        try:
            scored.run = await run_agent(agent, scored.question)
        except Exception as e:
            scored.error = f"agent failed: {type(e).__name__}: {e}"
            scored.scores = {"correctness": False}  # no answer is a wrong answer
            raise
        return scored.run.model_dump(mode="json")

    async def score(run: Run, example: Example | None) -> EvaluationResults:
        assert example is not None and example.inputs is not None
        scored = answers[example.inputs["question_id"]]
        question, agent_run = scored.question, scored.run
        if agent_run is None:
            return EvaluationResults(results=[])
        checks = {
            "expected_articles_cited": expected_articles_cited(question, agent_run),
            "calculator_inputs_correct": calculator_inputs_correct(question, agent_run),
            "award_amount_stated": award_amount_stated(question, agent_run),
        }
        scored.scores = {k: v for k, v in checks.items() if v is not None}
        try:
            judged = await judge_answer(judge_model, question, agent_run)
        except Exception as e:  # noqa: BLE001 - recorded in the report; the other scores stand
            scored.error = f"judge failed: {type(e).__name__}: {e}"
        else:
            scored.judge_reason = judged.verdict.reason
            scored.judge_usage = judged.usage
            verdicts = judged.verdict.model_dump(exclude={"reason"})
            scored.scores |= {
                k: v == "pass" for k, v in verdicts.items() if v != "not_applicable"
            }
        return EvaluationResults(
            results=[
                EvaluationResult(key=k, score=v, comment=scored.judge_reason)
                for k, v in scored.scores.items()
            ]
        )

    example_ids = sync_dataset(client, questions)
    await client.aevaluate(
        target,
        data=list(client.list_examples(example_ids=example_ids)),
        evaluators=[score],
        max_concurrency=MAX_CONCURRENT_QUESTIONS,
        experiment_prefix=model_id.split(".")[-1].split(":")[0],
        metadata={"models": model_id, "judge": judge_model_id},
    )
    return list(answers.values())
