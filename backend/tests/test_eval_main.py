"""The eval CLI's Bedrock pacing. Models are built, never called."""

from __future__ import annotations

import socket
import time

import pytest

from labor_law_agent.evals.__main__ import (
    AGENT_MODEL_IDS,
    AGENT_REQUESTS_PER_MINUTE,
    JUDGE_REQUESTS_PER_MINUTE,
    _paced_bedrock_model,
)


def test_pacing_stays_below_the_account_quotas() -> None:
    assert 0 < AGENT_REQUESTS_PER_MINUTE < 10
    assert 0 < JUDGE_REQUESTS_PER_MINUTE < 5


def test_paced_model_allows_no_burst(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK"):
        monkeypatch.delenv(name, raising=False)

    def no_network(*args: object) -> None:
        raise AssertionError("building the model must not use the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    now = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: now)

    model = _paced_bedrock_model(
        AGENT_MODEL_IDS["haiku"], max_tokens=10, requests_per_minute=AGENT_REQUESTS_PER_MINUTE
    )
    limiter = model.rate_limiter

    assert limiter is not None
    assert not limiter.acquire(blocking=False)  # the bucket starts empty
    now += 3600  # a long idle period still earns only one request
    assert limiter.acquire(blocking=False)
    assert not limiter.acquire(blocking=False)
