"""Unit tests for reusable PII redaction helpers and OTel wrappers."""

from __future__ import annotations

import logging

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from llm_obs.logging import build_redacted_log_payload
from llm_obs.redact import (
    RedactingLogFilter,
    RedactingSpanExporter,
    redact_attributes,
    redact_text,
)


def test_redact_text_covers_all_required_pii() -> None:
    raw = (
        "Email priya.nair@example.in, phone +91-9876543210 or 9123456780, "
        "PAN ABCDE1234F, Aadhaar 2345 6789 0123 and 2345-6789-0123 and 234567890123."
    )
    cleaned = redact_text(raw)
    assert "priya.nair@example.in" not in cleaned
    assert "9876543210" not in cleaned
    assert "9123456780" not in cleaned
    assert "ABCDE1234F" not in cleaned
    assert "2345 6789 0123" not in cleaned
    assert "2345-6789-0123" not in cleaned
    assert "234567890123" not in cleaned
    assert "[REDACTED_EMAIL]" in cleaned
    assert "[REDACTED_PHONE]" in cleaned
    assert "[REDACTED_PAN]" in cleaned
    assert "[REDACTED_AADHAAR]" in cleaned


def test_redact_text_preserves_trace_span_and_timestamps() -> None:
    trace_id = "0af7651916cd43dd8448eb211c80319c"
    span_id = "b7ad6b7169203331"
    traceparent = f"00-{trace_id}-{span_id}-01"
    numeric_span_id = "6123456789012345"
    iso_ts = "2026-12-19T13:42:18.123456Z"
    epoch_ms = "1766131938123"

    raw = (
        f"trace_id={trace_id} span_id={span_id} traceparent={traceparent} "
        f"nspan={numeric_span_id} ts={iso_ts} epoch={epoch_ms}"
    )
    assert redact_text(raw) == raw


def test_redact_attributes_skips_safe_metadata_keys() -> None:
    attrs = {
        "trace_id": "123456789012",
        "span_id": "9876543210",
        "traceparent": "00-12345678901234567890123456789012-1234567890123456-01",
        "customer.email": "alex@example.com",
        "llm_obs.prompt": "PAN ABCDE1234F phone +91 9876543210 aadhaar 1234-5678-9012",
    }
    redacted = redact_attributes(attrs)
    assert redacted["trace_id"] == "123456789012"
    assert redacted["span_id"] == "9876543210"
    assert redacted["traceparent"] == attrs["traceparent"]
    assert redacted["customer.email"] == "[REDACTED_EMAIL]"
    assert "ABCDE1234F" not in redacted["llm_obs.prompt"]
    assert "9876543210" not in redacted["llm_obs.prompt"]
    assert "1234-5678-9012" not in redacted["llm_obs.prompt"]


def test_redacting_span_exporter_redacts_attributes_and_events() -> None:
    inner = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(RedactingSpanExporter(inner)))
    tracer = provider.get_tracer("test")

    with tracer.start_as_current_span("test.op") as span:
        span.set_attribute("customer.email", "leak@example.com")
        span.set_attribute("llm_obs.prompt", "My PAN is ABCDE1234F and Aadhaar 1234 5678 9012")
        span.add_event(
            "request.received",
            attributes={"customer.contact": "call +91-9876543210"},
        )

    finished = inner.get_finished_spans()
    assert len(finished) == 1
    out = finished[0]
    assert out.attributes["customer.email"] == "[REDACTED_EMAIL]"
    assert "ABCDE1234F" not in out.attributes["llm_obs.prompt"]
    assert "1234 5678 9012" not in out.attributes["llm_obs.prompt"]
    assert "9876543210" not in out.events[0].attributes["customer.contact"]


def test_redacting_log_filter_and_payload() -> None:
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Customer %s phone %s PAN %s Aadhaar %s",
        args=("user@example.com", "+91 9876543210", "ABCDE1234F", "1234-5678-9012"),
        exc_info=None,
    )
    record.__dict__["email"] = "extra@example.com"
    record.__dict__["trace_id"] = "0af7651916cd43dd8448eb211c80319c"

    assert RedactingLogFilter().filter(record) is True
    payload = build_redacted_log_payload(record, "customer-support-demo")
    assert "user@example.com" not in payload["message"]
    assert "9876543210" not in payload["message"]
    assert "ABCDE1234F" not in payload["message"]
    assert "1234-5678-9012" not in payload["message"]
    assert payload["email"] == "[REDACTED_EMAIL]"
    assert payload["trace_id"] == "0af7651916cd43dd8448eb211c80319c"
