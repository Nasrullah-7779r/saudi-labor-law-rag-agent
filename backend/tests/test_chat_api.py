"""Black-box tests of the HTTP API: status, headers and parsed SSE events only."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fakes import FailingChatResponder, RecordingChatMetrics, RecordingChatResponder
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message, Scope

from labor_law_agent.api import create_app
from labor_law_agent.chat import ChatResponder, ChatTurn, StubChatResponder
from labor_law_agent.stream_events import StreamPart


def _client(responder: ChatResponder) -> TestClient:
    return TestClient(create_app(responder))


def _events(body: str) -> list[dict[str, Any] | str]:
    """Parse an SSE body into JSON events; the terminal marker stays the string '[DONE]'."""
    assert body.endswith("\n\n")
    out: list[dict[str, Any] | str] = []
    for frame in body.split("\n\n")[:-1]:
        assert frame.startswith("data: ")
        payload = frame[len("data: ") :]
        out.append(payload if payload == "[DONE]" else json.loads(payload))
    return out


def _types(events: list[dict[str, Any] | str]) -> list[str]:
    return [e if isinstance(e, str) else e["type"] for e in events]


def _of_type(events: list[dict[str, Any] | str], type_: str) -> list[dict[str, Any]]:
    return [e for e in events if isinstance(e, dict) and e["type"] == type_]


@pytest.fixture
def client() -> TestClient:
    return _client(StubChatResponder(delay_seconds=0))


def test_health_ok(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_chat_response_headers(client: TestClient) -> None:
    response = client.post("/chat", json={"message": "hello", "thread_id": "t-1"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-vercel-ai-ui-message-stream"] == "v1"


def test_chat_echoes_given_thread_id(client: TestClient) -> None:
    response = client.post("/chat", json={"message": "hello", "thread_id": "t-1"})
    assert response.headers["x-thread-id"] == "t-1"


def test_chat_generates_thread_id_when_omitted(client: TestClient) -> None:
    first = client.post("/chat", json={"message": "hello"})
    second = client.post("/chat", json={"message": "hello"})
    assert first.headers["x-thread-id"]
    assert first.headers["x-thread-id"] != second.headers["x-thread-id"]


def test_chat_stream_framing(client: TestClient) -> None:
    events = _events(client.post("/chat", json={"message": "hello"}).text)
    types = _types(events)
    assert types[0] == "start"
    assert types[-2:] == ["finish", "[DONE]"]
    assert _of_type(events, "start")[0]["messageId"]


def test_chat_text_parts_share_id_and_deltas_form_text(client: TestClient) -> None:
    events = _events(client.post("/chat", json={"message": "hello"}).text)
    types = _types(events)
    starts = _of_type(events, "text-start")
    deltas = _of_type(events, "text-delta")
    ends = _of_type(events, "text-end")
    assert len(starts) == 1
    assert len(ends) == 1
    assert len(deltas) >= 1
    assert types.index("text-start") < types.index("text-delta")
    assert types.index("text-end") > len(types) - 1 - types[::-1].index("text-delta")
    text_id = starts[0]["id"]
    assert {d["id"] for d in deltas} == {text_id}
    assert ends[0]["id"] == text_id
    assert "".join(d["delta"] for d in deltas).strip()


def test_chat_emits_tool_status(client: TestClient) -> None:
    events = _events(client.post("/chat", json={"message": "hello"}).text)
    statuses = _of_type(events, "data-tool-status")
    assert statuses
    for status in statuses:
        assert status["data"]["tool"] in {"search_labor_law", "calc_end_of_service"}
        assert status["data"]["state"] in {"running", "done"}


def test_chat_emits_citations(client: TestClient) -> None:
    events = _events(client.post("/chat", json={"message": "hello"}).text)
    citations = _of_type(events, "data-citations")
    assert len(citations) == 1
    items = citations[0]["data"]["citations"]
    assert items
    for item in items:
        assert isinstance(item["article_no"], int)
        assert isinstance(item["excerpt"], str)


def test_chat_emits_usage(client: TestClient) -> None:
    events = _events(client.post("/chat", json={"message": "hello"}).text)
    usage = _of_type(events, "data-usage")
    assert len(usage) == 1
    data = usage[0]["data"]
    assert set(data) == {"input_tokens", "output_tokens", "remaining_questions"}
    assert all(isinstance(v, int) for v in data.values())


@pytest.mark.parametrize(
    "body",
    [
        {"message": ""},
        {"message": "   \n\t"},
        {"message": "x" * 2001},
        {},
        {"thread_id": "t-1"},
        {"message": "hello", "thread_id": "t" * 129},
        {"message": "hello", "thread_id": ""},
    ],
    ids=["empty", "whitespace-only", "too-long", "missing", "missing-with-thread", "thread-too-long", "thread-empty"],
)
def test_chat_rejects_invalid_request(client: TestClient, body: dict[str, Any]) -> None:
    response = client.post("/chat", json=body)
    assert response.status_code == 422
    assert not response.headers["content-type"].startswith("text/event-stream")
    assert "[DONE]" not in response.text


def test_chat_accepts_boundary_lengths(client: TestClient) -> None:
    response = client.post("/chat", json={"message": "x" * 2000, "thread_id": "t" * 128})
    assert response.status_code == 200


def test_chat_midstream_failure_reports_error_in_band() -> None:
    response = _client(FailingChatResponder()).post("/chat", json={"message": "hello"})
    assert response.status_code == 200
    events = _events(response.text)
    errors = _of_type(events, "error")
    assert len(errors) == 1
    assert errors[0]["errorText"]
    assert "boom" not in response.text
    assert _types(events)[0] == "start"
    assert _types(events)[-3:] == ["error", "finish", "[DONE]"]


def test_chat_midstream_failure_still_reports_turn_finished() -> None:
    metrics = RecordingChatMetrics()
    client = TestClient(create_app(FailingChatResponder(), metrics=metrics))
    assert client.post("/chat", json={"message": "hello"}).status_code == 200
    assert len(metrics.turns) == 1
    input_tokens, output_tokens, latency_ms = metrics.turns[0]
    assert (input_tokens, output_tokens) == (0, 0)
    assert latency_ms > 0


def _post_chat_recording_sends(app: FastAPI, log: list[str]) -> None:
    """Drive POST /chat over raw ASGI, appending each body frame to ``log`` as it is sent.

    TestClient buffers the whole body, so it can't show what happens before the stream ends.
    """
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/chat",
        "raw_path": b"/chat",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }

    async def receive() -> Message:
        return {"type": "http.request", "body": b'{"message": "hello"}', "more_body": False}

    async def send(message: Message) -> None:
        if message["type"] != "http.response.body":
            return
        body = message.get("body", b"").decode()
        if body:
            event = _events(body)[0]
            log.append(f"sent {event if isinstance(event, str) else event['type']}")
        if not message.get("more_body", False):
            log.append("stream end")

    asyncio.run(app(scope, receive, send))


class _LoggingChatResponder(RecordingChatResponder):
    def __init__(self, log: list[str]) -> None:
        super().__init__()
        self._log = log

    async def respond(self, turn: ChatTurn) -> AsyncIterator[StreamPart]:
        async for part in super().respond(turn):
            yield part
        self._log.append("responder finished")


def test_chat_flushes_traces_once_after_responder_and_before_stream_ends() -> None:
    log: list[str] = []
    app = create_app(_LoggingChatResponder(log), flush_traces=lambda: log.append("flush"))
    _post_chat_recording_sends(app, log)
    assert log.count("flush") == 1
    flushed_at = log.index("flush")
    assert log.index("responder finished") < flushed_at
    assert log.index("sent finish") < flushed_at
    assert flushed_at < log.index("sent [DONE]") < log.index("stream end")


def test_chat_midstream_failure_still_flushes_traces_once() -> None:
    log: list[str] = []
    app = create_app(FailingChatResponder(), flush_traces=lambda: log.append("flush"))
    _post_chat_recording_sends(app, log)
    assert log.count("flush") == 1
    assert log.index("sent error") < log.index("flush") < log.index("sent [DONE]")
