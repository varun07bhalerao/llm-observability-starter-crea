"""Structured, PII-redacted logging setup with OTLP export to Loki."""

from __future__ import annotations

import atexit
import json
import logging
import time
from typing import Any

from opentelemetry import context as otel_context, trace
from opentelemetry.exporter.otlp.proto.grpc.log_exporter import OTLPLogExporter
from opentelemetry.logs import SeverityNumber, set_logger_provider
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import SERVICE_NAME, Resource

from llm_obs.redact import RedactingLogFilter, redact_text, redact_value

_STD_RECORD_ATTRS: frozenset[str] = frozenset(
    {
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
        "message",
        "asctime",
    }
)


def _severity_number(levelno: int) -> SeverityNumber:
    if levelno >= logging.CRITICAL:
        return SeverityNumber.FATAL
    if levelno >= logging.ERROR:
        return SeverityNumber.ERROR
    if levelno >= logging.WARNING:
        return SeverityNumber.WARN
    if levelno >= logging.INFO:
        return SeverityNumber.INFO
    return SeverityNumber.DEBUG


def _current_trace_context() -> tuple[str, str]:
    span = trace.get_current_span()
    ctx = span.get_span_context() if span is not None else None
    if ctx is not None and ctx.is_valid:
        return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"
    return "", ""


def _shutdown_logger_provider(provider: LoggerProvider) -> None:
    try:
        provider.force_flush()
    finally:
        provider.shutdown()


def build_redacted_log_payload(record: logging.LogRecord, service_name: str) -> dict[str, Any]:
    """Build a JSON-serializable, PII-redacted structured log payload."""
    trace_id, span_id = _current_trace_context()
    payload: dict[str, Any] = {
        "service_name": service_name,
        "level": record.levelname,
        "logger": record.name,
        "message": redact_text(record.getMessage()),
    }
    if trace_id:
        payload["trace_id"] = trace_id
    if span_id:
        payload["span_id"] = span_id

    for key, value in record.__dict__.items():
        if key in _STD_RECORD_ATTRS or key.startswith("_"):
            continue
        payload[key] = redact_value(value, key=key)

    return payload


class RedactingJsonFormatter(logging.Formatter):
    """Formats Python log records as single-line JSON with PII redacted."""

    def __init__(self, service_name: str) -> None:
        super().__init__()
        self._service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            build_redacted_log_payload(record, self._service_name),
            default=str,
        )


class RedactingOtlpLoggingHandler(logging.Handler):
    """Python logging.Handler that redacts body and attributes before OTLP export to Loki."""

    def __init__(
        self,
        service_name: str,
        logger_provider: LoggerProvider,
        level: int = logging.INFO,
    ) -> None:
        super().__init__(level=level)
        self._service_name = service_name
        self._otel_logger = logger_provider.get_logger(service_name)
        self._redactor = RedactingLogFilter()
        self.addFilter(self._redactor)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._redactor.filter(record)
            payload = build_redacted_log_payload(record, self._service_name)
            flat_attrs: dict[str, Any] = {}
            for key, value in payload.items():
                if isinstance(value, (str, int, float, bool)):
                    flat_attrs[key] = value
                elif value is not None:
                    flat_attrs[key] = json.dumps(value, default=str)

            self._otel_logger.emit(
                timestamp=int(record.created * 1e9),
                observed_timestamp=time.time_ns(),
                context=otel_context.get_current(),
                severity_number=_severity_number(record.levelno),
                severity_text=record.levelname,
                body=json.dumps(payload, default=str),
                attributes=flat_attrs,
                event_name=str(payload["event"]) if "event" in payload else None,
            )
        except Exception:
            self.handleError(record)


def configure_logging(
    service_name: str = "llm-app",
    otlp_endpoint: str = "http://localhost:4317",
    logger_name: str | None = None,
    level: int = logging.INFO,
) -> logging.Logger:
    """Configure structured, PII-redacted logging exported via OTLP gRPC to Loki."""
    resource = Resource.create({SERVICE_NAME: service_name})
    provider = LoggerProvider(resource=resource)
    exporter = OTLPLogExporter(endpoint=otlp_endpoint, insecure=True)
    provider.add_log_record_processor(BatchLogRecordProcessor(exporter))

    set_logger_provider(provider)
    atexit.register(_shutdown_logger_provider, provider)

    target_logger = logging.getLogger(logger_name or service_name)
    target_logger.setLevel(level)
    target_logger.propagate = False

    if not any(isinstance(h, RedactingOtlpLoggingHandler) for h in target_logger.handlers):
        target_logger.addHandler(
            RedactingOtlpLoggingHandler(
                service_name=service_name,
                logger_provider=provider,
                level=level,
            )
        )

    if not any(
        isinstance(h, logging.StreamHandler) and isinstance(h.formatter, RedactingJsonFormatter)
        for h in target_logger.handlers
    ):
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.addFilter(RedactingLogFilter())
        stream_handler.setFormatter(RedactingJsonFormatter(service_name))
        target_logger.addHandler(stream_handler)

    return target_logger
