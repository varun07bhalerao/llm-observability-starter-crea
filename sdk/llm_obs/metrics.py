"""Bounded-cardinality OTel metrics with trace-based exemplars.

Only strictly bounded labels are permitted:
    route, model, prompt_version, status_class, outcome, tool, reason, direction

Never pass user_id, session_id, prompt, question, email, phone, pan, or trace_id
as metric labels.
"""

from __future__ import annotations

import atexit
import os
from dataclasses import dataclass

from opentelemetry import metrics
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics import Histogram, MeterProvider
from opentelemetry.sdk.metrics._internal.exemplar import TraceBasedExemplarFilter
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import SERVICE_NAME, Resource

# Explicit allowlist of bounded label keys (enforced defensively).
ALLOWED_METRIC_LABELS: frozenset[str] = frozenset(
    {
        "route",
        "model",
        "prompt_version",
        "status_class",
        "outcome",
        "tool",
        "reason",
        "direction",
    }
)


def sanitize_metric_labels(labels: dict[str, str]) -> dict[str, str]:
    """Keep only allowlisted bounded-cardinality metric labels."""
    return {k: str(v) for k, v in labels.items() if k in ALLOWED_METRIC_LABELS}


def status_class(status_code: int) -> str:
    """Bucket an HTTP status code into a bounded class (2xx, 4xx, 5xx, other)."""
    if 200 <= status_code < 300:
        return "2xx"
    if 400 <= status_code < 500:
        return "4xx"
    if 500 <= status_code < 600:
        return "5xx"
    return "other"


@dataclass
class LlmObsMetrics:
    """Typed handle holding all bounded-cardinality LLM observability instruments."""

    requests: metrics.Counter
    errors: metrics.Counter
    request_duration_s: metrics.Histogram
    ttft_s: metrics.Histogram
    tokens: metrics.Counter
    cost_usd: metrics.Counter
    cost_inr: metrics.Counter
    retrieval_quality_score: metrics.Histogram
    retrieval_doc_count: metrics.Histogram
    silent_failure: metrics.Counter
    mcp_tool_calls: metrics.Counter
    mcp_retries: metrics.Counter
    trust_score: metrics.Histogram
    replay_pass: metrics.Counter


def _shutdown_meter_provider(provider: MeterProvider) -> None:
    try:
        provider.force_flush()
    finally:
        provider.shutdown()


def _create_instruments(meter: metrics.Meter) -> LlmObsMetrics:
    return LlmObsMetrics(
        requests=meter.create_counter(
            name="llm_obs_requests",
            unit="1",
            description="Total HTTP requests to LLM endpoints",
        ),
        errors=meter.create_counter(
            name="llm_obs_errors",
            unit="1",
            description="Total errored HTTP requests (4xx/5xx) to LLM endpoints",
        ),
        request_duration_s=meter.create_histogram(
            name="llm_obs_request_duration",
            unit="s",
            description="End-to-end request duration in seconds",
        ),
        ttft_s=meter.create_histogram(
            name="llm_obs_ttft",
            unit="s",
            description="Time to first token in seconds",
        ),
        tokens=meter.create_counter(
            name="llm_obs_tokens",
            unit="1",
            description="Token usage by direction (input / output)",
        ),
        cost_usd=meter.create_counter(
            name="llm_obs_cost_usd",
            unit="1",
            description="Estimated inference cost in USD",
        ),
        cost_inr=meter.create_counter(
            name="llm_obs_cost_inr",
            unit="1",
            description="Estimated inference cost in INR",
        ),
        retrieval_quality_score=meter.create_histogram(
            name="llm_obs_retrieval_quality_score",
            unit="1",
            description="Top document cosine similarity score per retrieval",
        ),
        retrieval_doc_count=meter.create_histogram(
            name="llm_obs_retrieval_doc_count",
            unit="1",
            description="Number of retrieved documents per retrieval",
        ),
        silent_failure=meter.create_counter(
            name="llm_obs_silent_failure",
            unit="1",
            description="HTTP 200 silent failures by reason",
        ),
        mcp_tool_calls=meter.create_counter(
            name="llm_obs_mcp_tool_calls",
            unit="1",
            description="Total MCP tool calls by tool and outcome",
        ),
        mcp_retries=meter.create_counter(
            name="llm_obs_mcp_retries",
            unit="1",
            description="MCP tool retry attempts (attempt > 1) by tool and outcome",
        ),
        trust_score=meter.create_histogram(
            name="llm_obs_trust_score",
            unit="1",
            description="Answer grounding trust score (0-100)",
        ),
        replay_pass=meter.create_counter(
            name="llm_obs_replay_pass",
            unit="1",
            description="Time-travel replay executions that improved trust score",
        ),
    )


def configure_metrics(
    service_name: str = "llm-app",
    otlp_endpoint: str = "http://localhost:4317",
    export_interval_ms: int | None = None,
) -> LlmObsMetrics:
    """Set up a MeterProvider with OTLP export, explicit buckets, and trace-based exemplars."""
    interval = (
        export_interval_ms
        if export_interval_ms is not None
        else int(os.getenv("OTEL_METRIC_EXPORT_INTERVAL", "5000"))
    )
    resource = Resource.create({SERVICE_NAME: service_name})
    exporter = OTLPMetricExporter(endpoint=otlp_endpoint, insecure=True)
    reader = PeriodicExportingMetricReader(exporter, export_interval_millis=interval)

    views = [
        View(
            instrument_type=Histogram,
            instrument_name="llm_obs_request_duration",
            aggregation=ExplicitBucketHistogramAggregation(
                boundaries=[0.01, 0.025, 0.05, 0.1, 0.2, 0.35, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0]
            ),
        ),
        View(
            instrument_type=Histogram,
            instrument_name="llm_obs_ttft",
            aggregation=ExplicitBucketHistogramAggregation(
                boundaries=[0.05, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.75, 1.0, 2.0]
            ),
        ),
        View(
            instrument_type=Histogram,
            instrument_name="llm_obs_retrieval_quality_score",
            aggregation=ExplicitBucketHistogramAggregation(
                boundaries=[0.0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.35, 0.5, 0.75, 1.0]
            ),
        ),
        View(
            instrument_type=Histogram,
            instrument_name="llm_obs_retrieval_doc_count",
            aggregation=ExplicitBucketHistogramAggregation(
                boundaries=[0.0, 1.0, 2.0, 3.0, 5.0]
            ),
        ),
        View(
            instrument_type=Histogram,
            instrument_name="llm_obs_trust_score",
            aggregation=ExplicitBucketHistogramAggregation(
                boundaries=[0.0, 20.0, 40.0, 50.0, 65.0, 80.0, 90.0, 100.0]
            ),
        ),
    ]

    provider = MeterProvider(
        resource=resource,
        metric_readers=[reader],
        exemplar_filter=TraceBasedExemplarFilter(),
        views=views,
    )
    metrics.set_meter_provider(provider)
    atexit.register(_shutdown_meter_provider, provider)

    meter = metrics.get_meter("llm_obs")
    return _create_instruments(meter)


def noop_metrics() -> LlmObsMetrics:
    """Return a no-op LlmObsMetrics handle usable before configure_metrics() runs."""
    return _create_instruments(metrics.get_meter("llm_obs"))
