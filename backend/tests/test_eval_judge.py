"""judge_answer: which user turns reach the judge under which tag."""

from __future__ import annotations

import asyncio
import re

import pytest
from fakes import ScriptedChatModel
from langchain_core.messages import AIMessage

from labor_law_agent.evals.agent_run import AgentRun, TokenUsage
from labor_law_agent.evals.judge import JudgeVerdict, judge_answer
from labor_law_agent.evals.questions import EvalQuestion, QuestionType


def _grading_sections(turns: list[str]) -> dict[str, str]:
    """Judges a question with ``turns`` and returns the XML sections the judge model received."""
    verdict = {
        "reason": "ok",
        "correctness": "pass",
        "groundedness": "pass",
        "retrieval_relevance": "pass",
    }
    model = ScriptedChatModel(
        script=[
            AIMessage(
                content="",
                tool_calls=[{"name": JudgeVerdict.__name__, "args": verdict, "id": "1"}],
            )
        ]
    )
    question = EvalQuestion(
        id="q1",
        type=QuestionType.FOLLOW_UP,
        language="en",
        turns=turns,
        reference_answer="reference",
        expected_articles=[53],
    )
    run = AgentRun(
        answer="answer",
        retrieved_articles=[],
        calculator_requests=[],
        calculator_results=[],
        usage=TokenUsage(),
        model_seconds=0,
    )

    asyncio.run(judge_answer(model, question, run))

    grading_input = str(model.seen[0][-1].content)
    return dict(re.findall(r"<(\w+)>\n(.*?)\n</\1>", grading_input, re.DOTALL))


@pytest.mark.parametrize(
    ("turns", "earlier", "final"),
    [
        (["first turn", "second turn"], "first turn", "second turn"),
        (["only turn"], "None", "only turn"),
    ],
    ids=["follow-up", "single-turn"],
)
def test_judge_receives_earlier_turns_apart_from_the_final_one(
    turns: list[str], earlier: str, final: str
) -> None:
    sections = _grading_sections(turns)

    assert sections["earlier_user_messages"] == earlier
    assert sections["final_user_message"] == final
