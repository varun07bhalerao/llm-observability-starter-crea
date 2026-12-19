
"""Local MCP-style tools for the Customer Support demo.

These endpoints simulate a separate tool service. The agent will call
them over HTTP so attendees can implement traceparent propagation.
"""
import json
import logging
import os
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from fastapi import APIRouter, Request
from opentelemetry import trace
from opentelemetry.propagate import extract
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from pydantic import BaseModel, Field

from llm_obs import attributes as attrs
from llm_obs.redact import redact_text

router = APIRouter(prefix="/mcp/tools", tags=["MCP Tools"])
tracer = trace.get_tracer("customer-support-demo.mcp")
logger = logging.getLogger(os.getenv("LLM_OBS_SERVICE_NAME", "customer-support-demo"))


@contextmanager
def _mcp_server_span(
    tool_name: str,
    http_request: Request,
    payload: dict[str, Any],
) -> Iterator[Span]:
    """Start a SERVER span linked to the incoming W3C traceparent header."""
    parent_ctx = extract(dict(http_request.headers))
    with tracer.start_as_current_span(
        f"mcp.server.{tool_name}",
        context=parent_ctx,
        kind=SpanKind.SERVER,
    ) as span:
        redacted_input = redact_text(json.dumps(payload, default=str))
        span.set_attribute(attrs.MCP_TOOL_NAME, tool_name)
        span.set_attribute("http.request.method", "POST")
        span.set_attribute("http.route", f"/mcp/tools/{tool_name}")
        span.set_attribute("tool.input", redacted_input)
        span.add_event(
            "mcp.tool.invoked",
            attributes={"mcp.tool.name": tool_name, "tool.input": redacted_input},
        )
        try:
            yield span
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            raise


# -------------------------------------------------------------------
# Customer Support Knowledge Base
# -------------------------------------------------------------------

POLICIES = {
    "refund": {
        "title": "Refund Policy",
        "content": (
            "Customers can request a refund within 30 days of purchase. "
            "Refund requests must include the order ID. Approved refunds "
            "are returned to the original payment method within 5-7 business days."
        ),
    },
    "billing": {
        "title": "Billing Support SLA",
        "content": (
            "Billing queries receive an initial response within 24 business "
            "hours. Duplicate charges and failed payments are treated as "
            "high-priority billing incidents."
        ),
    },
    "escalation": {
        "title": "Ticket Escalation",
        "content": (
            "Customers can request escalation when an issue remains "
            "unresolved after the initial support response. Critical "
            "account access and payment issues should be marked urgent."
        ),
    },
}

PRICING = {
    "basic": {
        "name": "Basic",
        "monthly_price": 19,
        "currency": "USD",
        "features": ["1 user"],
    },
    "pro": {
        "name": "Pro",
        "monthly_price": 49,
        "currency": "USD",
        "features": ["5 users"],
    },
    "enterprise": {
        "name": "Enterprise",
        "monthly_price": None,
        "currency": "USD",
        "features": ["Custom pricing", "Dedicated support"],
    },
}

class PolicyRequest(BaseModel):
    topic: str = Field(min_length=1)


class PricingRequest(BaseModel):
    tier: str = Field(min_length=1)


class TicketRequest(BaseModel):
    customer_email: str
    issue: str = Field(min_length=1)
    priority: str = "normal"


@router.post("/lookup_policy")
async def lookup_policy(request: PolicyRequest, http_request: Request) -> dict[str, Any]:
    """Look up a Customer Support policy."""
    payload = request.model_dump()
    with _mcp_server_span("lookup_policy", http_request, payload) as span:
        topic = request.topic.lower().strip()
        result: dict[str, Any] = {
            "found": False,
            "message": "No matching policy was found.",
        }
        for key, policy in POLICIES.items():
            if key in topic or topic in key:
                result = {"found": True, **policy}
                break

        span.set_attribute("http.response.status_code", 200)
        span.set_attribute("tool.output", redact_text(json.dumps(result, default=str)))
        span.set_status(Status(StatusCode.OK))
        logger.info(
            "mcp_tool_executed tool=lookup_policy topic=%s found=%s",
            request.topic,
            result["found"],
            extra={
                "event": "mcp.tool.executed",
                "tool_name": "lookup_policy",
                "tool_input": json.dumps(payload, default=str),
                "tool_output": json.dumps(result, default=str),
            },
        )
        return result


@router.post("/lookup_pricing")
async def lookup_pricing(request: PricingRequest, http_request: Request) -> dict[str, Any]:
    """Look up a subscription plan."""
    payload = request.model_dump()
    with _mcp_server_span("lookup_pricing", http_request, payload) as span:
        tier = request.tier.lower().strip()
        pricing = PRICING.get(tier)

        if not pricing:
            result: dict[str, Any] = {
                "found": False,
                "message": "Pricing tier not found.",
                "available_tiers": list(PRICING.keys()),
            }
        else:
            result = {"found": True, **pricing}

        span.set_attribute("http.response.status_code", 200)
        span.set_attribute("tool.output", redact_text(json.dumps(result, default=str)))
        span.set_status(Status(StatusCode.OK))
        logger.info(
            "mcp_tool_executed tool=lookup_pricing tier=%s found=%s",
            request.tier,
            result["found"],
            extra={
                "event": "mcp.tool.executed",
                "tool_name": "lookup_pricing",
                "tool_input": json.dumps(payload, default=str),
                "tool_output": json.dumps(result, default=str),
            },
        )
        return result


@router.post("/create_ticket")
async def create_ticket(request: TicketRequest, http_request: Request) -> dict[str, Any]:
    """Create a simulated support ticket."""
    payload = request.model_dump()
    with _mcp_server_span("create_ticket", http_request, payload) as span:
        result: dict[str, Any] = {
            "created": True,
            "ticket_id": f"TKT-{uuid.uuid4().hex[:8].upper()}",
            "customer_email": request.customer_email,
            "issue": request.issue,
            "priority": request.priority,
            "status": "open",
            "message": "Your support ticket has been created.",
        }
        span.set_attribute("http.response.status_code", 200)
        span.set_attribute("customer.email", request.customer_email)
        span.set_attribute("tool.output", redact_text(json.dumps(result, default=str)))
        span.set_status(Status(StatusCode.OK))
        logger.info(
            "mcp_tool_executed tool=create_ticket email=%s issue=%s ticket_id=%s",
            request.customer_email,
            request.issue,
            result["ticket_id"],
            extra={
                "event": "mcp.tool.executed",
                "tool_name": "create_ticket",
                "customer_email": request.customer_email,
                "issue": request.issue,
                "tool_input": json.dumps(payload, default=str),
                "tool_output": json.dumps(result, default=str),
            },
        )
        return result
