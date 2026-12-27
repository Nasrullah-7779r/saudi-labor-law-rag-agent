"""Test doubles. Not shipped in the package."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Iterable, Iterator
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolCallChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field, SkipValidation

from labor_law_agent.chat import ChatTurn
from labor_law_agent.ingest.parser import Article
from labor_law_agent.retrieval import RetrievedArticle
from labor_law_agent.stream_events import (
    StreamPart,
    TextStartPart,
    ToolName,
    ToolStatus,
    ToolStatusPart,
    Usage,
    UsagePart,
)
from labor_law_agent.usage_guard import QuotaReason

_TOKEN = re.compile(r"\w+")


def _tokens(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN.findall(text)}


class InMemoryLawRetriever:
    """LawRetriever fake: token-overlap ranking, ties broken by article number."""

    def __init__(self, articles: Iterable[Article]) -> None:
        self._articles = list(articles)

    def search(self, query: str, k: int = 4) -> list[RetrievedArticle]:
        q = _tokens(query)
        scored = [(len(q & _tokens(a.text_ar)) / (len(q) or 1), a) for a in self._articles]
        scored = [s for s in scored if s[0] > 0]
        scored.sort(key=lambda s: (-s[0], s[1].article_no))
        return [
            RetrievedArticle(
                article_no=a.article_no, chapter=a.chapter, text_ar=a.text_ar, score=score
            )
            for score, a in scored[:k]
        ]


class FailingChatResponder:
    """ChatResponder fake: streams one text part, then raises mid-stream."""

    async def respond(self, turn: ChatTurn) -> AsyncIterator[StreamPart]:
        yield TextStartPart(id="text-1")
        raise RuntimeError("boom")


class RecordingChatResponder:
    """ChatResponder fake: records each turn it is asked to answer, emits one usage part."""

    def __init__(self, input_tokens: int = 10, output_tokens: int = 5) -> None:
        self.turns: list[ChatTurn] = []
        self._usage = Usage(
            input_tokens=input_tokens, output_tokens=output_tokens, remaining_questions=0
        )

    async def respond(self, turn: ChatTurn) -> AsyncIterator[StreamPart]:
        self.turns.append(turn)
        yield TextStartPart(id="text-1")
        yield UsagePart(data=self._usage.model_copy())


class ToolCallingChatResponder:
    """ChatResponder fake: one search tool call (running, then done), then one usage part."""

    def __init__(self, input_tokens: int = 10, output_tokens: int = 5) -> None:
        self._usage = Usage(
            input_tokens=input_tokens, output_tokens=output_tokens, remaining_questions=0
        )

    async def respond(self, turn: ChatTurn) -> AsyncIterator[StreamPart]:
        yield ToolStatusPart(data=ToolStatus(tool="search_labor_law", state="running"))
        yield ToolStatusPart(
            data=ToolStatus(tool="search_labor_law", state="done", article_nos=[77])
        )
        yield UsagePart(data=self._usage.model_copy())


class RecordingChatMetrics:
    """ChatMetrics fake: keeps every call as a plain value for assertions."""

    def __init__(self) -> None:
        self.quota_rejections: list[QuotaReason] = []
        self.tool_calls: list[ToolName] = []
        self.turns: list[tuple[int, int, float]] = []
        self.daily_totals: list[int] = []

    def quota_rejected(self, reason: QuotaReason) -> None:
        self.quota_rejections.append(reason)

    def tool_called(self, tool: ToolName) -> None:
        self.tool_calls.append(tool)

    def turn_finished(self, input_tokens: int, output_tokens: int, latency_ms: float) -> None:
        self.turns.append((input_tokens, output_tokens, latency_ms))

    def global_daily_tokens(self, total: int) -> None:
        self.daily_totals.append(total)


class ScriptedChatModel(BaseChatModel):
    """Chat model fake replaying scripted ``AIMessage``s, one per model call.

    Streams content word by word, then a final chunk carrying tool calls and usage metadata
    (what real providers do), so the agent sees the same shape as in production.
    A script entry that is an ``Exception`` is raised instead.
    """

    # Unvalidated: pydantic would run AIMessage's validator on an Exception entry and crash.
    script: SkipValidation[list[AIMessage | Exception]]
    calls: int = 0
    seen: list[list[BaseMessage]] = Field(
        default_factory=list
    )  # messages received on each model call

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:  # type: ignore[override]
        return self

    def _next(self, messages: list[BaseMessage] | None = None) -> AIMessage:
        self.seen.append(list(messages or []))
        entry = self.script[self.calls]
        self.calls += 1
        if isinstance(entry, Exception):
            raise entry
        return entry

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._next(messages))])

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        message = self._next(messages)
        text = message.content if isinstance(message.content, str) else ""
        for piece in re.findall(r"\S+\s*", text):
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content="",
                tool_call_chunks=[
                    ToolCallChunk(name=c["name"], args=json.dumps(c["args"]), id=c["id"], index=i)
                    for i, c in enumerate(message.tool_calls)
                ],
                usage_metadata=message.usage_metadata,
                chunk_position="last",
            )
        )
