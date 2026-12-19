"""Reusable PII redaction helpers and OTel span/log safety wrappers.

Redacts:
- Emails
- Indian phone numbers: ``(?:\\+91[\\s-]?)?[6-9]\\d{9}``
- PAN IDs: ``[A-Z]{5}[0-9]{4}[A-Z]``
- Aadhaar-style 12-digit numbers (with optional spaces or hyphens)

Preserves ``trace_id``, ``span_id``, ``parent_span_id``, ``traceparent``,
``tracestate``, and timestamp fields without modification.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import Status, StatusCode

# ---------------------------------------------------------------------------
# Compiled PII patterns
# ---------------------------------------------------------------------------

EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PAN_PATTERN = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
# Match 12-digit Aadhaar-style numbers (grouped 4-4-4 or contiguous) only when
# NOT embedded inside longer alphanumeric/hex strings like trace_id or span_id.
AADHAAR_PATTERN = re.compile(
    r"(?<![0-9A-Za-z])(?:\d{4}[\s-]\d{4}[\s-]\d{4}|\d{12})(?![0-9A-Za-z])"
)
# Match Indian phone numbers based on (?:\+91[\s-]?)?[6-9]\d{9}, bounded so
# 10-digit substrings inside longer hex/numeric IDs or timestamps are ignored.
INDIAN_PHONE_PATTERN = re.compile(
    r"(?<![0-9A-Za-z])(?:\+91[\s-]?)?[6-9]\d{9}(?![0-9A-Za-z])"
)

# Order matters: Aadhaar (12 digits) runs before Indian phone (10 digits) so a
# 12-digit number starting with 6-9 is redacted once as Aadhaar.
_REDACTION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (EMAIL_PATTERN, "[REDACTED_EMAIL]"),
    (PAN_PATTERN, "[REDACTED_PAN]"),
    (AADHAAR_PATTERN, "[REDACTED_AADHAAR]"),
    (INDIAN_PHONE_PATTERN, "[REDACTED_PHONE]"),
)

# Metadata keys that must never be mutated by regex redaction.
SAFE_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "trace_id",
        "span_id",
        "parent_span_id",
        "traceparent",
        "tracestate",
        "timestamp",
        "time",
        "observed_timestamp",
        "event.timestamp",
        "otel.timestamp",
        "start_time",
        "end_time",
    }
)


def _is_safe_key(key: str | None) -> bool:
    if not key:
        return False
    lowered = key.lower()
    if lowered in SAFE_METADATA_KEYS:
        return True
    return lowered.endswith(("_trace_id", "_span_id", ".trace_id", ".span_id", "_timestamp"))


def redact_text(text: str) -> str:
    """Return *text* with emails, PANs, Aadhaar-style numbers, and Indian phones redacted."""
    redacted = text
    for pattern, replacement in _REDACTION_RULES:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_value(value: Any, key: str | None = None) -> Any:
    """Recursively redact PII in strings, mappings, and sequences."""
    if _is_safe_key(key):
        return value
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {k: redact_value(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(item, key=key) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, key=key) for item in value)
    return value


def redact_attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a shallow copy of span/log attributes with PII values redacted."""
    if not attributes:
        return {}
    return {str(k): redact_value(v, key=str(k)) for k, v in attributes.items()}


def _redact_event(event: Event) -> Event:
    return Event(
        name=redact_text(event.name),
        attributes=redact_attributes(event.attributes),
        timestamp=event.timestamp,
    )


def _redact_span(span: ReadableSpan) -> ReadableSpan:
    status = span.status
    if status is not None and status.description:
        status = Status(
            status_code=status.status_code,
            description=redact_text(status.description),
        )
    elif status is None:
        status = Status(status_code=StatusCode.UNSET)

    redacted_events = [_redact_event(event) for event in (span.events or ())]
    return ReadableSpan(
        name=redact_text(span.name),
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=redact_attributes(span.attributes),
        events=redacted_events,
        links=span.links,
        kind=span.kind,
        instrumentation_scope=span.instrumentation_scope,
        status=status,
        start_time=span.start_time,
        end_time=span.end_time,
    )


class RedactingSpanExporter(SpanExporter):
    """Wrap any OTel SpanExporter to redact span attributes, events, and status before export."""

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        redacted = [_redact_span(span) for span in spans]
        return self._inner.export(redacted)

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


class RedactingLogFilter(logging.Filter):
    """Logging filter that redacts PII from LogRecord message, args, and string extras."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            record.msg = redact_text(rendered)
            record.args = ()
        except Exception:
            if isinstance(record.msg, str):
                record.msg = redact_text(record.msg)
            if record.args:
                record.args = redact_value(record.args)

        for key, value in list(record.__dict__.items()):
            if key in {
                "name",
                "msg",
                "args",
                "levelname",
                "levelno",
                "pathname",
                "filename",
                "module",
                "exc_info",
                "exc_text",
                "stack_info",
                "lineno",
                "funcName",
                "created",
                "msecs",
                "relativeCreated",
                "thread",
                "threadName",
                "processName",
                "process",
                "taskName",
            }:
                continue
            if _is_safe_key(key):
                continue
            if isinstance(value, (str, Mapping, list, tuple)):
                record.__dict__[key] = redact_value(value, key=key)

        return True
