"""LLM Observability SDK — public API."""

from llm_obs.logging import configure_logging
from llm_obs.metrics import LlmObsMetrics, configure_metrics, noop_metrics, status_class
from llm_obs.pricing import USD_TO_INR, compute_cost, compute_cost_inr, known_models, usd_to_inr
from llm_obs.redact import RedactingLogFilter, RedactingSpanExporter, redact_attributes, redact_text
from llm_obs.tracer import configure

__all__ = [
    "LlmObsCallbackHandler",
    "LlmObsMetrics",
    "RedactingLogFilter",
    "RedactingSpanExporter",
    "USD_TO_INR",
    "compute_cost",
    "compute_cost_inr",
    "configure",
    "configure_logging",
    "configure_metrics",
    "known_models",
    "noop_metrics",
    "redact_attributes",
    "redact_text",
    "status_class",
    "usd_to_inr",
]
__version__ = "0.1.0"


def __getattr__(name: str):
    if name == "LlmObsCallbackHandler":
        from llm_obs.handler import LlmObsCallbackHandler

        return LlmObsCallbackHandler
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
