"""run_experiment with a fake LangSmith client, a scripted agent and a scripted judge."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Iterator
from typing import Any, cast

import pytest
from fakes import InMemoryLawRetriever, ScriptedChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import Client
from langsmith.schemas import Example

from labor_law_agent.agent import build_agent
from labor_law_agent.evals.judge import JudgeVerdict
from labor_law_agent.evals.langsmith_experiment import run_experiment, sync_dataset
from labor_law_agent.evals.questions import EvalQuestion
from labor_law_agent.evals.report import Score, ScoredAnswer, summarize

DATASET_ID = uuid.UUID(int=1)
MODEL = "us.anthropic.claude-haiku-4-5-20251001-v1:0"  # summarize prices known models


class FakeLangSmithClient:
    """One dataset held in memory. ``aevaluate`` runs examples one at a time, last first."""

    def __init__(self) -> None:
        self.examples: dict[uuid.UUID, Example] = {}
        self.created = False

    def has_dataset(self, *, dataset_name: str) -> bool:
        return self.created

    def create_dataset(self, dataset_name: str) -> Any:
        self.created = True
        return self.read_dataset(dataset_name=dataset_name)

    def read_dataset(self, *, dataset_name: str) -> Any:
        return Example(id=DATASET_ID)  # only ``.id`` is read

    def list_examples(
        self, *, dataset_id: uuid.UUID | None = None, example_ids: list[uuid.UUID] | None = None
    ) -> Iterator[Example]:
        ids = list(self.examples) if example_ids is None else list(reversed(example_ids))
        return iter([self.examples[i] for i in ids])

    def create_examples(self, *, dataset_id: uuid.UUID, examples: list[dict[str, Any]]) -> None:
        for example in examples:
            assert example["id"] not in self.examples, "duplicate example"
            self.examples[example["id"]] = Example(**example)

    def update_examples(self, *, dataset_id: uuid.UUID, updates: list[dict[str, Any]]) -> None:
        for update in updates:
            assert update["id"] in self.examples, "update of a missing example"
            self.examples[update["id"]] = Example(**update)

    async def aevaluate(
        self, target: Any, *, data: list[Example], evaluators: list[Any], **kwargs: Any
    ) -> None:
        for example in data:
            with contextlib.suppress(Exception):  # the real client logs it and goes on
                await target(example.inputs)
            for evaluator in evaluators:
                await evaluator(None, example)


def _question(question_id: str, turn: str = "question") -> EvalQuestion:
    return EvalQuestion(
        id=question_id,
        type="lookup",
        language="en",
        turns=[turn],
        reference_answer="reference",
        expected_articles=[53],
    )


def _verdict(reason: str) -> AIMessage:
    args = {
        "reason": reason,
        "correctness": "pass",
        "groundedness": "not_applicable",
        "retrieval_relevance": "fail",
    }
    return AIMessage(
        content="",
        tool_calls=[{"name": JudgeVerdict.__name__, "args": args, "id": reason}],
        usage_metadata={"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
    )


def _experiment(
    agent_script: list[AIMessage | Exception], judge_script: list[AIMessage | Exception]
) -> list[ScoredAnswer]:
    """Runs questions q1..q3; the fake client executes them as q3, q2, q1."""
    agent = build_agent(
        ScriptedChatModel(script=agent_script), InMemoryLawRetriever([]), InMemorySaver()
    )
    return asyncio.run(
        run_experiment(
            cast(Client, FakeLangSmithClient()),
            agent,
            ScriptedChatModel(script=judge_script),
            [_question("q1"), _question("q2"), _question("q3")],
            model_id="agent-model",
            judge_model_id="judge-model",
        )
    )


JUDGED = {
    "expected_articles_cited": True,
    "correctness": True,
    "retrieval_relevance": False,
}
DETERMINISTIC = {"expected_articles_cited": True}


def _says(question_id: str) -> AIMessage:
    return AIMessage(content=f"{question_id}: Article 53")


def test_scores_are_collected_in_question_order() -> None:
    answers = _experiment(
        [_says("q3"), _says("q2"), _says("q1")],
        [_verdict("q3"), _verdict("q2"), _verdict("q1")],
    )

    assert [a.question.id for a in answers] == ["q1", "q2", "q3"]
    for answer in answers:
        assert answer.run is not None
        assert answer.run.answer.startswith(answer.question.id)
        assert answer.judge_reason == answer.question.id
        assert answer.scores == JUDGED
        assert answer.judge_usage.input_tokens == 7
        assert answer.error == ""


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("throttled"), AIMessage(content="no verdict")],
    ids=["call-raises", "unreadable-reply"],
)
def test_judge_failure_keeps_deterministic_scores(failure: AIMessage | Exception) -> None:
    answers = _experiment(
        [_says("q3"), _says("q2"), _says("q1")],
        [_verdict("q3"), failure, _verdict("q1")],
    )

    failed = answers[1]
    assert failed.scores == DETERMINISTIC
    assert failed.error.startswith("judge failed: ")
    assert [a.scores for a in (answers[0], answers[2])] == [JUDGED, JUDGED]


def test_agent_failure_does_not_lose_the_other_questions() -> None:
    answers = _experiment(
        [_says("q3"), RuntimeError("bedrock down"), _says("q1")],
        [_verdict("q3"), _verdict("q1")],
    )

    failed = answers[1]
    assert failed.run is None
    assert failed.scores == {"correctness": False}
    assert failed.error == "agent failed: RuntimeError: bedrock down"
    assert [a.scores for a in (answers[0], answers[2])] == [JUDGED, JUDGED]
    summary = summarize(answers, model_id=MODEL, judge_model_id=MODEL, date="2026-12-27")
    assert summary.scores["all"]["correctness"] == Score(passed=2, total=3)


def test_sync_dataset_updates_existing_examples() -> None:
    client = FakeLangSmithClient()
    first = sync_dataset(cast(Client, client), [_question("q1")])

    second = sync_dataset(cast(Client, client), [_question("q1", "reworded"), _question("q2")])

    assert second[0] == first[0]
    assert len(client.examples) == 2
    assert client.examples[first[0]].inputs == {"question_id": "q1", "turns": ["reworded"]}
