"""Chat metrics: what one `POST /chat` turn reports to CloudWatch.

``CloudWatchChatMetrics`` writes each metric as one CloudWatch Embedded Metric Format (EMF) line
to stdout with Powertools ``single_metric``. Lambda sends stdout to CloudWatch Logs, which turns
EMF lines into metrics. ``single_metric`` prints immediately, so there is no buffer to flush and
nothing is lost if a stream fails half-way (Lambda Web Adapter has no handler for ``log_metrics``).

Every metric also gets a ``service`` dimension from ``POWERTOOLS_SERVICE_NAME`` (set by Terraform).
The daily token alarm in ``infra/live/alarms.tf`` matches on it, so keep the two names in step.

Docs: Powertools for AWS Lambda (Python) 3.x, Metrics > single_metric and "Flushing metrics
manually" (https://docs.powertools.aws.dev/lambda/python/latest/core/metrics/).
"""

from __future__ import annotations

from typing import Protocol

from aws_lambda_powertools.metrics import MetricUnit, single_metric

from labor_law_agent.stream_events import ToolName
from labor_law_agent.usage_guard import QuotaReason

CHAT_METRICS_NAMESPACE = "SaudiLaborLawAgent"
GLOBAL_DAILY_TOKENS_METRIC = "GlobalDailyTokens"  # keep in sync with infra/live/alarms.tf


class ChatMetrics(Protocol):
    def quota_rejected(self, reason: QuotaReason) -> None:
        """A question was refused by the usage guard."""
        ...

    def tool_called(self, tool: ToolName) -> None:
        """The agent started one tool call."""
        ...

    def turn_finished(self, input_tokens: int, output_tokens: int, latency_ms: float) -> None:
        """A turn ended. Tokens are 0 when the model reported no usage."""
        ...

    def global_daily_tokens(self, total: int) -> None:
        """The day's token total across the demo, after this turn was recorded."""
        ...


class NoChatMetrics:
    """Emits nothing: the stub app and tests that do not check metrics."""

    def quota_rejected(self, reason: QuotaReason) -> None:
        pass

    def tool_called(self, tool: ToolName) -> None:
        pass

    def turn_finished(self, input_tokens: int, output_tokens: int, latency_ms: float) -> None:
        pass

    def global_daily_tokens(self, total: int) -> None:
        pass


class CloudWatchChatMetrics:
    def _emit(
        self, name: str, unit: MetricUnit, value: float, dimensions: dict[str, str] | None = None
    ) -> None:
        with single_metric(
            name=name,
            unit=unit,
            value=value,
            namespace=CHAT_METRICS_NAMESPACE,
            default_dimensions=dimensions,
        ):
            pass

    def quota_rejected(self, reason: QuotaReason) -> None:
        self._emit("QuotaRejections", MetricUnit.Count, 1, {"reason": reason})

    def tool_called(self, tool: ToolName) -> None:
        self._emit("ToolCalls", MetricUnit.Count, 1, {"tool": tool})

    def turn_finished(self, input_tokens: int, output_tokens: int, latency_ms: float) -> None:
        self._emit("InputTokens", MetricUnit.Count, input_tokens)
        self._emit("OutputTokens", MetricUnit.Count, output_tokens)
        self._emit("TurnLatency", MetricUnit.Milliseconds, latency_ms)

    def global_daily_tokens(self, total: int) -> None:
        self._emit(GLOBAL_DAILY_TOKENS_METRIC, MetricUnit.Count, total)
