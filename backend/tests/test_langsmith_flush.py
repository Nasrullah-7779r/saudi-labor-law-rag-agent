"""`flush_langsmith_traces` against a real LangSmith client and a local stand-in server."""

from __future__ import annotations

import gzip
import logging
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import zstandard
from langsmith import Client, run_trees
from langsmith.run_trees import RunTree

from labor_law_agent.langsmith_flush import flush_langsmith_traces

# Long enough that an unflushed upload is still in flight when the assertion runs.
INGEST_DELAY_SECONDS = 0.5


class _IngestServer(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _IngestHandler)
        self.ingested: list[bytes] = []


class _IngestHandler(BaseHTTPRequestHandler):
    server: _IngestServer

    def do_GET(self) -> None:  # the client reads /info before uploading
        self._reply()

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        encoding = self.headers.get("Content-Encoding")
        if encoding == "gzip":
            body = gzip.decompress(body)
        elif encoding == "zstd":
            body = zstandard.ZstdDecompressor().decompressobj().decompress(body)
        time.sleep(INGEST_DELAY_SECONDS)
        self.server.ingested.append(body)
        self._reply()

    def _reply(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def ingest_server() -> Iterator[_IngestServer]:
    server = _IngestServer()
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def client(ingest_server: _IngestServer, monkeypatch: pytest.MonkeyPatch) -> Iterator[Client]:
    """A real client installed as the process-wide cached one that LangChain's tracer uses."""
    # Would send copies of each run to other endpoints.
    monkeypatch.delenv("LANGSMITH_RUNS_ENDPOINTS", raising=False)
    monkeypatch.delenv("LANGCHAIN_RUNS_ENDPOINTS", raising=False)
    client = Client(api_url=f"http://127.0.0.1:{ingest_server.server_port}", api_key="test-key")
    # No public setter; monkeypatch restores whatever was cached before.
    monkeypatch.setattr(run_trees, "_CLIENT", client)
    _ = client.info  # fetch now, so the upload thread can't race the server shutdown
    yield client
    monkeypatch.undo()
    client.close(timeout=5)


def test_finished_run_is_delivered_when_flush_returns(
    ingest_server: _IngestServer, client: Client
) -> None:
    run = RunTree(name="chat-turn", run_type="chain", inputs={}, client=client)
    run.post()
    run.end(outputs={"answer": "final-update-marker"})
    run.patch()

    flush_langsmith_traces()

    assert b"final-update-marker" in b"".join(ingest_server.ingested)


def test_flush_failure_is_logged_and_swallowed(
    client: Client, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(self: Client, timeout: float | None = None) -> None:
        raise RuntimeError("LangSmith unreachable")

    monkeypatch.setattr(Client, "flush", fail)  # Client has __slots__

    with caplog.at_level(logging.WARNING):
        flush_langsmith_traces()

    assert [r.levelno for r in caplog.records] == [logging.WARNING]
