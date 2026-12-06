"""`CloudWatchChatMetrics` prints CloudWatch Embedded Metric Format (EMF) lines to stdout."""

from __future__ import annotations

import json

import pytest

from labor_law_agent.chat_metrics import CHAT_METRICS_NAMESPACE, CloudWatchChatMetrics


def test_quota_rejected_prints_valid_emf_line(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "labor-law-test")
    CloudWatchChatMetrics().quota_rejected("ip_quota")

    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    emf = json.loads(lines[0])
    directive = emf["_aws"]["CloudWatchMetrics"][0]
    assert directive["Namespace"] == CHAT_METRICS_NAMESPACE == "SaudiLaborLawAgent"
    assert directive["Metrics"] == [{"Name": "QuotaRejections", "Unit": "Count"}]
    assert emf["QuotaRejections"] == [1.0]  # Powertools writes values as a list
    assert set(directive["Dimensions"][0]) == {"service", "reason"}
    assert emf["reason"] == "ip_quota"
    assert emf["service"] == "labor-law-test"
