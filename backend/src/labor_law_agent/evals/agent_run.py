"""Asks the agent one eval question and records what the scorers need.

Docs (langchain 1.5 / langchain-core 1.8): the agent's result ``messages`` hold ``AIMessage``s
with ``tool_calls`` and ``usage_metadata``, and ``ToolMessage``s whose ``artifact`` is the hit list
of ``search_labor_law`` (see ``labor_law_agent.agent``).
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel, ValidationError

from labor_law_agent.agent import CALCULATOR_TOOL_NAME, SEARCH_TOOL_NAME
from labor_law_agent.calculator import EndOfServiceRequest
from labor_law_agent.evals.questions import EvalQuestion
from labor_law_agent.retrieval import RetrievedArticle


class TokenUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0


class AgentRun(BaseModel):
    answer: str
    retrieved_articles: list[RetrievedArticle]  # every turn, best-scoring hit per article
    calculator_requests: list[EndOfServiceRequest]  # valid calls made in the scored turn
    calculator_results: list[str]  # calculator output from every turn, as the model saw it
    usage: TokenUsage  # answering calls in every turn; excludes embeddings and history summaries
    # Bedrock's own time for the scored turn's model calls. Not wall time, which would include the
    # eval's wait for its rate limit; leaves out search and calculator time.
    model_seconds: float


def _calculator_requests(messages: list[Any]) -> list[EndOfServiceRequest]:
    requests: list[EndOfServiceRequest] = []
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        for call in message.tool_calls:
            if call["name"] != CALCULATOR_TOOL_NAME:
                continue
            try:
                requests.append(EndOfServiceRequest.model_validate(call["args"]))
            except ValidationError:
                continue  # the tool rejected it too; the agent may retry
    return requests


def _model_seconds(message: Any) -> float:
    """langchain-aws 1.9 reports Converse's ``metrics.latencyMs`` as a one-item list."""
    if not isinstance(message, AIMessage):
        return 0.0
    latency_ms = message.response_metadata.get("metrics", {}).get("latencyMs", 0)
    return (sum(latency_ms) if isinstance(latency_ms, list) else latency_ms) / 1000


async def run_agent(agent: CompiledStateGraph[Any], question: EvalQuestion) -> AgentRun:
    """``agent`` needs a checkpointer: turns share one new thread."""
    articles: dict[int, RetrievedArticle] = {}
    calculator_results: list[str] = []
    usage = TokenUsage()
    turn_messages: list[Any] = []
    seen_ids: set[str | None] = set()
    config: Any = {"configurable": {"thread_id": f"eval-{question.id}"}}

    for text in question.turns:
        state = await agent.ainvoke({"messages": [HumanMessage(text)]}, config)
        # The state holds the whole thread; keep only the messages this turn added.
        turn_messages = [m for m in state["messages"] if m.id not in seen_ids]
        seen_ids.update(m.id for m in turn_messages)
        for message in turn_messages:
            if isinstance(message, AIMessage) and message.usage_metadata:
                usage.input_tokens += message.usage_metadata["input_tokens"]
                usage.output_tokens += message.usage_metadata["output_tokens"]
            elif isinstance(message, ToolMessage) and message.name == CALCULATOR_TOOL_NAME:
                calculator_results.append(message.text)
            elif isinstance(message, ToolMessage) and message.name == SEARCH_TOOL_NAME:
                for hit in message.artifact or []:
                    best = articles.get(hit.article_no)
                    if best is None or hit.score > best.score:
                        articles[hit.article_no] = hit

    final = turn_messages[-1]
    return AgentRun(
        answer=final.text if isinstance(final, AIMessage) else "",
        retrieved_articles=sorted(articles.values(), key=lambda a: -a.score),
        calculator_requests=_calculator_requests(turn_messages),
        calculator_results=calculator_results,
        usage=usage,
        model_seconds=sum(_model_seconds(m) for m in turn_messages),
    )
