"""run_agent with the real agent graph, a scripted model and in-memory law."""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

from fakes import InMemoryLawRetriever, ScriptedChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from labor_law_agent.agent import CALCULATOR_TOOL_NAME, SEARCH_TOOL_NAME, build_agent
from labor_law_agent.evals.agent_run import TokenUsage, run_agent
from labor_law_agent.evals.questions import EvalQuestion
from labor_law_agent.ingest.parser import Article

ARTICLES = [
    Article(
        article_no=number,
        chapter=None,
        part=None,
        text_ar=text,
        source_url="https://laws.boe.gov.sa/",
        version=date(2025, 2, 19),
    )
    for number, text in ((53, "فترة التجربة"), (75, "مهلة الإشعار"))
]


def _message(
    content: str = "", *, tokens: tuple[int, int], call: tuple[str, dict[str, Any]] | None = None
) -> AIMessage:
    calls = [{"name": call[0], "args": call[1], "id": f"call-{tokens[0]}"}] if call else []
    return AIMessage(
        content=content,
        tool_calls=calls,
        usage_metadata={
            "input_tokens": tokens[0],
            "output_tokens": tokens[1],
            "total_tokens": sum(tokens),
        },
    )


def _calculation(wage: str) -> tuple[str, dict[str, Any]]:
    args = {
        "last_monthly_wage": wage,
        "start_date": "2016-01-01",
        "end_date": "2024-01-01",
        "reason": "employer_termination",
        "calendar": "gregorian",
    }
    return CALCULATOR_TOOL_NAME, args


def test_two_turn_question_records_the_right_scope_per_field() -> None:
    model = ScriptedChatModel(
        script=[
            _message(tokens=(100, 1), call=(SEARCH_TOOL_NAME, {"query": "التجربة"})),
            _message(tokens=(200, 2), call=_calculation("6000")),
            _message("first answer", tokens=(300, 3)),
            _message(tokens=(400, 4), call=(SEARCH_TOOL_NAME, {"query": "الإشعار"})),
            _message(tokens=(500, 5), call=_calculation("10000")),
            _message("second answer", tokens=(600, 6)),
        ]
    )
    agent = build_agent(model, InMemoryLawRetriever(ARTICLES), InMemorySaver())
    question = EvalQuestion(
        id="two-turns",
        type="follow_up",
        language="ar",
        turns=["first question", "second question"],
        reference_answer="reference",
        expected_articles=[53],
    )

    run = asyncio.run(run_agent(agent, question))

    assert run.answer == "second answer"
    assert sorted(a.article_no for a in run.retrieved_articles) == [53, 75]
    assert [r.last_monthly_wage for r in run.calculator_requests] == [10000]
    assert len(run.calculator_results) == 2
    assert run.usage == TokenUsage(input_tokens=2100, output_tokens=21)
