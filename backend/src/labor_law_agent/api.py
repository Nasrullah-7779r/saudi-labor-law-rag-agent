"""HTTP API: `POST /chat` (SSE stream) and `GET /health`.

Run behind Lambda Web Adapter in response-stream mode. Production app: `labor_law_agent.main:app`;
stub app with no AWS access: `uvicorn labor_law_agent.api:app`.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Literal

from aws_lambda_powertools import Logger
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from labor_law_agent.chat import ChatResponder, ChatTurn, StubChatResponder
from labor_law_agent.chat_metrics import ChatMetrics, NoChatMetrics
from labor_law_agent.stream_events import (
    SSE_DONE,
    UI_MESSAGE_STREAM_HEADER,
    UI_MESSAGE_STREAM_VERSION,
    ErrorPart,
    FinishPart,
    StartPart,
    ToolStatusPart,
    UsagePart,
    encode_sse,
)
from labor_law_agent.usage_guard import Admission, QuotaExceeded, QuotaReason, UsageGuard

# Structured JSON logs; service name from POWERTOOLS_SERVICE_NAME (set by Terraform).
logger = Logger()

MAX_MESSAGE_CHARS = 2000
MAX_THREAD_ID_CHARS = 128
# Set by Lambda Web Adapter from the API Gateway event
# (https://aws.github.io/aws-lambda-web-adapter/features/request-context.html).
REQUEST_CONTEXT_HEADER = "x-amzn-request-context"


class ChatRequest(BaseModel):
    # Stripped before the length check, so whitespace-only input is rejected.
    message: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_MESSAGE_CHARS)
    ]
    thread_id: str | None = Field(default=None, min_length=1, max_length=MAX_THREAD_ID_CHARS)


class HealthResponse(BaseModel):
    status: Literal["ok"]


class QuotaExceededResponse(BaseModel):
    error: QuotaReason


class _GatewayIdentity(BaseModel):
    sourceIp: str = Field(min_length=1)


class _GatewayRequestContext(BaseModel):
    """The parts of API Gateway's request context this API reads (wire names kept)."""

    model_config = ConfigDict(extra="ignore")
    requestId: str | None = None
    identity: _GatewayIdentity | None = None


def _gateway_context(request: Request) -> _GatewayRequestContext | None:
    raw = request.headers.get(REQUEST_CONTEXT_HEADER)
    if not raw:
        return None
    try:
        return _GatewayRequestContext.model_validate_json(raw)
    except ValidationError:
        logger.warning("unparseable request context header")
        return None


def _source_ip(request: Request, context: _GatewayRequestContext | None) -> str:
    """API Gateway's `identity.sourceIp`; `X-Forwarded-For` is client-controlled, so ignored.

    Falls back to the socket peer when run without the adapter (local dev, tests).
    """
    if context is not None and context.identity is not None:
        return context.identity.sourceIp
    return request.client.host if request.client else "unknown"


async def _message_stream(
    responder: ChatResponder,
    turn: ChatTurn,
    guard: UsageGuard | None,
    admission: Admission | None,
    metrics: ChatMetrics,
    flush_traces: Callable[[], None] | None,
) -> AsyncIterator[str]:
    started = time.perf_counter()
    input_tokens = output_tokens = 0
    yield encode_sse(StartPart(messageId=f"msg-{uuid.uuid4().hex}"))
    try:
        async for part in responder.respond(turn):
            if isinstance(part, ToolStatusPart) and part.data.state == "running":
                metrics.tool_called(part.data.tool)
            if isinstance(part, UsagePart):
                input_tokens += part.data.input_tokens
                output_tokens += part.data.output_tokens
                if guard is not None and admission is not None:
                    part.data.remaining_questions = admission.remaining_questions
                    daily_total = await asyncio.to_thread(
                        guard.record, part.data.input_tokens + part.data.output_tokens
                    )
                    if daily_total is not None:
                        metrics.global_daily_tokens(daily_total)
            yield encode_sse(part)
    except Exception:
        # Headers (200) are already sent; report the failure in-band.
        logger.exception("chat stream failed", extra={"thread_id": turn.thread_id})
        yield encode_sse(ErrorPart(errorText="Something went wrong. Please try again."))
    latency_ms = (time.perf_counter() - started) * 1000
    metrics.turn_finished(input_tokens, output_tokens, latency_ms)
    logger.info(
        "chat turn finished",
        extra={
            "thread_id": turn.thread_id,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "latency_ms": round(latency_ms),
        },
    )
    yield encode_sse(FinishPart())
    # Must run before the stream closes: Lambda freezes the process right after that.
    if flush_traces is not None:
        await asyncio.to_thread(flush_traces)
    yield SSE_DONE


def create_app(
    responder: ChatResponder,
    guard: UsageGuard | None = None,
    cors_origins: tuple[str, ...] = (),
    metrics: ChatMetrics | None = None,
    flush_traces: Callable[[], None] | None = None,
) -> FastAPI:
    """``guard=None`` disables quotas (stub app, tests that don't exercise them).

    ``metrics=None`` emits no metrics. ``flush_traces`` is called once per turn, after the last
    message part and before the stream closes; it must not raise.
    """
    chat_metrics: ChatMetrics = metrics if metrics is not None else NoChatMetrics()
    app = FastAPI(title="Saudi Labor Law RAG Agent")
    # FastAPI 0.162: explicit origins, no credentials; expose the follow-up thread header.
    # https://fastapi.tiangolo.com/tutorial/cors/
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cors_origins),
            allow_methods=["POST"],
            allow_headers=["Content-Type"],
            expose_headers=["X-Thread-Id"],
        )

    @app.get("/health")
    async def health() -> HealthResponse:
        return HealthResponse(status="ok")

    @app.post(
        "/chat", response_model=None, responses={429: {"model": QuotaExceededResponse}}
    )
    async def chat(
        request: ChatRequest, http_request: Request
    ) -> StreamingResponse | JSONResponse:
        context = _gateway_context(http_request)
        # Lambda Web Adapter serves one request at a time per instance, so a process-wide
        # correlation id cannot leak into another request's logs.
        logger.set_correlation_id(context.requestId if context else None)
        admission: Admission | None = None
        if guard is not None:
            try:
                admission = await asyncio.to_thread(
                    guard.admit, _source_ip(http_request, context)
                )
            except QuotaExceeded as e:
                chat_metrics.quota_rejected(e.reason)
                logger.info("question rejected", extra={"reason": e.reason})
                return JSONResponse(
                    status_code=429, content=QuotaExceededResponse(error=e.reason).model_dump()
                )
        turn = ChatTurn(message=request.message, thread_id=request.thread_id or uuid.uuid4().hex)
        return StreamingResponse(
            _message_stream(responder, turn, guard, admission, chat_metrics, flush_traces),
            media_type="text/event-stream",
            headers={
                UI_MESSAGE_STREAM_HEADER: UI_MESSAGE_STREAM_VERSION,
                "Cache-Control": "no-cache",
                "X-Thread-Id": turn.thread_id,
            },
        )

    return app


app = create_app(
    StubChatResponder(),
    cors_origins=("http://localhost:5173", "http://127.0.0.1:5173"),
)
