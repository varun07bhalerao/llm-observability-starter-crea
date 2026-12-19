
import asyncio
import hashlib
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any


import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from opentelemetry import trace
from opentelemetry.propagate import extract, inject
from opentelemetry.trace import SpanKind, Status, StatusCode
from llm_obs import (
    LlmObsMetrics,
    attributes as attrs,
    compute_cost,
    configure,
    configure_logging,
    configure_metrics,
    noop_metrics,
    status_class,
    usd_to_inr,
)
from llm_obs.redact import redact_text

from .mcp_tools import router as mcp_router
from .trust_score import compute_trust_score, init_replay_db, load_incident, save_incident


# ---------------------------------------------------------
# Configuration
# ---------------------------------------------------------

SERVICE_NAME = os.getenv("LLM_OBS_SERVICE_NAME", "customer-support-demo")
USE_REAL_LLM = os.getenv("USE_REAL_LLM", "false").lower() in ("true", "1", "yes")
LLM_MODE = os.getenv("LLM_MODE", "mock").lower() if USE_REAL_LLM else "mock"
DEMO_DATA_DIR = Path(
    os.getenv("DEMO_DATA_DIR", str(Path(__file__).resolve().parent.parent / "data"))
)
MCP_BASE_URL = os.getenv("MCP_BASE_URL", "http://127.0.0.1:8000")
OTLP_ENDPOINT = os.getenv("OTLP_ENDPOINT", "http://localhost:4317")
USD_TO_INR_RATE = float(os.getenv("USD_TO_INR", "84.0"))
# Used only to compute shadow USD/INR cost in offline mock mode (pricing.compute_cost("mock") stays 0.0).
MOCK_PRICING_MODEL = os.getenv("MOCK_PRICING_MODEL", "gpt-4o")
HIGH_COST_MICRO_USD = int(os.getenv("HIGH_COST_MICRO_USD", "700"))
POOR_RETRIEVAL_THRESHOLD = float(os.getenv("POOR_RETRIEVAL_THRESHOLD", "0.20"))

ACTIVE_CHAOS_PROFILE: str | None = None

tracer = trace.get_tracer("customer-support-demo")
logger = logging.getLogger(SERVICE_NAME)
obs_metrics: LlmObsMetrics = noop_metrics()
_current_route: ContextVar[str] = ContextVar("current_route", default="unknown")


def _estimate_cost(model_name: str, input_tokens: int, output_tokens: int) -> tuple[float, float]:
    """Return (cost_usd, cost_inr) using pricing.py; mock mode uses MOCK_PRICING_MODEL."""
    pricing_model = MOCK_PRICING_MODEL if LLM_MODE == "mock" else model_name
    cost_usd = compute_cost(pricing_model, input_tokens, output_tokens)
    if cost_usd is None:
        return 0.0, 0.0
    return cost_usd, usd_to_inr(cost_usd, rate=USD_TO_INR_RATE)


# ---------------------------------------------------------
# Customer Support Knowledge Base (loaded from demo/data/policy_docs.json)
# ---------------------------------------------------------

_FALLBACK_KNOWLEDGE_BASE = [
    {
        "id": "refund-policy",
        "title": "Refund Policy",
        "content": (
            "Customers can request a refund within 30 days of purchase. "
            "Refund requests must include the order ID. Approved refunds "
            "are returned to the original payment method within 5-7 business days."
        ),
    },
]


def _load_knowledge_base() -> list[dict[str, str]]:
    policy_path = DEMO_DATA_DIR / "policy_docs.json"
    if policy_path.is_file():
        with policy_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list) and data:
            return data
    logger.warning("policy_docs.json not found at %s; using fallback KB", policy_path)
    return _FALLBACK_KNOWLEDGE_BASE


KNOWLEDGE_BASE = _load_knowledge_base()


# ---------------------------------------------------------
# Request and response models
# ---------------------------------------------------------

class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    prompt_version: str = "v1"
    user_id: str = "demo-user"
    session_id: str = "demo-session"
    email: str = "alex@example.com"
    phone: str = "+91-9876543210"
    pan: str = "ABCDE1234F"


class AgentRequest(AskRequest):
    customer_email: str | None = None
    issue: str = "Customer needs help with a billing question"


class ReplayRequest(BaseModel):
    overrides: dict[str, str] = Field(default_factory=dict)


class ChaosRequest(BaseModel):
    profile: str | None = None


VALID_CHAOS_PROFILES = {
    None,
    "slow_rag",
    "poor_retrieval",
    "rate_limit",
    "mcp_retry_loop",
    "silent_bad",
    "v2_regression",
}

def fake_embedding(text: str, dimensions: int = 128) -> list[float]:
    """Generate a deterministic local embedding for offline retrieval."""

    vector = [0.0] * dimensions

    for word in re.findall(r"\w+", text.lower()):
        digest = hashlib.sha256(word.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % dimensions

        # Use the final digest bit to determine the direction.
        value = 1.0 if digest[4] % 2 == 0 else -1.0
        vector[index] += value

    # Normalize the vector.
    magnitude = sum(value * value for value in vector) ** 0.5

    if magnitude:
        vector = [value / magnitude for value in vector]

    return vector

def cosine_similarity(
    vector_a: list[float],
    vector_b: list[float],
) -> float:
    """Calculate cosine similarity between two vectors."""

    return sum(
        a * b for a, b in zip(vector_a, vector_b)
    )

# ---------------------------------------------------------
# Pipeline stage 1: Retrieve
# ---------------------------------------------------------

async def retrieve(question: str) -> list[dict[str, str]]:
    """Retrieve relevant customer-support documents."""

    with tracer.start_as_current_span("rag.retrieve") as span:
        start_time = time.perf_counter()
        span.set_attribute("retrieval.question", redact_text(question))
        span.add_event("retrieval.started", attributes={"query": redact_text(question)})

        if ACTIVE_CHAOS_PROFILE == "slow_rag":
            await asyncio.sleep(2.1)

        if ACTIVE_CHAOS_PROFILE == "poor_retrieval":
            irrelevant_doc = {
                "id": "irrelevant-document",
                "title": "Unrelated Information",
                "content": "The weather forecast is sunny today.",
            }
            question_vector = fake_embedding(question)
            doc_vector = fake_embedding(f"{irrelevant_doc['title']} {irrelevant_doc['content']}")
            irrelevant_score = max(0.0, cosine_similarity(question_vector, doc_vector))
            docs = [irrelevant_doc]
            scores = [round(irrelevant_score, 4)]
            quality_score = scores[0]
            avg_score = scores[0]
            is_poor = True
        else:
            question_vector = fake_embedding(question)
            scored_documents = []

            for document in KNOWLEDGE_BASE:
                document_text = f"{document['title']} {document['content']}"
                document_vector = fake_embedding(document_text)

                score = cosine_similarity(question_vector, document_vector)
                scored_documents.append((score, document))

            scored_documents.sort(key=lambda item: item[0], reverse=True)

            selected = [
                (round(score, 4), document)
                for score, document in scored_documents[:2]
                if score > 0
            ]
            docs = [document for _, document in selected]
            scores = [score for score, _ in selected]
            quality_score = scores[0] if scores else 0.0
            avg_score = round(sum(scores) / len(scores), 4) if scores else 0.0
            is_poor = (len(docs) == 0) or (quality_score < POOR_RETRIEVAL_THRESHOLD)

        elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)
        quality_score_pct = int(round(quality_score * 100))
        context_preview = "\n---\n".join(
            f"{doc['title']}: {doc['content']}" for doc in docs
        )
        route = _current_route.get()
        retrieval_outcome = "empty" if len(docs) == 0 else ("poor" if is_poor else "ok")
        obs_metrics.retrieval_quality_score.record(
            quality_score,
            {"route": route, "outcome": retrieval_outcome},
        )
        obs_metrics.retrieval_doc_count.record(
            len(docs),
            {"route": route, "outcome": retrieval_outcome},
        )
        policy_titles = ", ".join(doc["title"] for doc in docs)
        span.set_attribute(attrs.RETRIEVAL_DOC_COUNT, len(docs))
        span.set_attribute(attrs.RETRIEVAL_QUALITY_SCORE, quality_score)
        span.set_attribute(attrs.RETRIEVAL_QUALITY_SCORE_PCT, quality_score_pct)
        span.set_attribute(attrs.RETRIEVAL_AVG_SCORE, avg_score)
        span.set_attribute(attrs.RETRIEVAL_IS_POOR, is_poor)
        span.set_attribute("retrieval.latency_ms", elapsed_ms)
        span.set_attribute("retrieval.titles", policy_titles)
        span.set_attribute(attrs.LLM_OBS_RETRIEVED_CONTEXT, redact_text(context_preview[:4000]))
        span.add_event(
            "retrieval.completed",
            attributes={
                attrs.RETRIEVAL_DOC_COUNT: len(docs),
                attrs.RETRIEVAL_QUALITY_SCORE: quality_score,
                attrs.RETRIEVAL_IS_POOR: is_poor,
                "retrieval.titles": policy_titles,
            },
        )
        logger.info(
            "retrieval_completed doc_count=%d quality_score=%.4f titles=%s",
            len(docs),
            quality_score,
            policy_titles or "none",
            extra={
                "event": "retrieval.completed",
                "route": route,
                "doc_count": len(docs),
                "quality_score": quality_score,
                "is_poor": is_poor,
                "policy_titles": policy_titles,
            },
        )
        if len(docs) == 0:
            logger.warning(
                "retrieval_empty doc_count=0 quality_score=%.4f latency_ms=%.2f question=%s",
                quality_score,
                elapsed_ms,
                question,
                extra={
                    "event": "retrieval.empty",
                    "doc_count": 0,
                    "quality_score": quality_score,
                    "is_poor": True,
                    "latency_ms": elapsed_ms,
                },
            )
        elif is_poor:
            logger.warning(
                "retrieval_poor doc_count=%d quality_score=%.4f latency_ms=%.2f question=%s",
                len(docs),
                quality_score,
                elapsed_ms,
                question,
                extra={
                    "event": "retrieval.poor",
                    "doc_count": len(docs),
                    "quality_score": quality_score,
                    "is_poor": True,
                    "latency_ms": elapsed_ms,
                },
            )
        span.set_status(Status(StatusCode.OK))
        return docs

# ---------------------------------------------------------
# Pipeline stage 2: Construct prompt
# ---------------------------------------------------------

def construct_prompt(
    question: str,
    documents: list[dict[str, str]],
    prompt_version: str = "v1",
) -> str:
    """Build the prompt using retrieved knowledge-base content."""

    with tracer.start_as_current_span("prompt.construct") as span:
        context = "\n".join(
            f"{document['title']}: {document['content']}"
            for document in documents
        )

        if prompt_version == "v2":
            prompt = (
                "You are a customer support assistant. "
                "Answer the customer using the context below. "
                "Be detailed and repeat relevant information where possible. "
                "Provide a lengthy explanation.\n\n"
                f"Context:\n{context}\n\n"
                f"Customer question: {question}"
            )
        else:
            prompt = (
                "You are a helpful customer support assistant. "
                "Answer briefly using only the supplied context. "
                "If the context does not contain the answer, say so.\n\n"
                f"Context:\n{context}\n\n"
                f"Customer question: {question}"
            )

        span.set_attribute(attrs.PROMPT_VERSION, prompt_version)
        span.set_attribute("prompt.length_chars", len(prompt))
        span.set_attribute("prompt.length_words", len(prompt.split()))
        span.set_attribute(attrs.LLM_OBS_PROMPT, redact_text(prompt[:4000]))
        span.set_status(Status(StatusCode.OK))
        return prompt


# ---------------------------------------------------------
# Pipeline stage 3: Infer
# ---------------------------------------------------------

async def infer(
    prompt: str,
    prompt_version: str = "v1",
) -> dict[str, Any]:
    """Generate an answer using mock, Ollama, or OpenAI mode."""

    start_time = time.perf_counter()
    simulated_ttft_ms = 0.0
    input_tokens = 0
    output_tokens = 0

    if LLM_MODE == "mock":
        model_name = "mock"
    elif LLM_MODE == "ollama":
        model_name = os.getenv("OLLAMA_MODEL", "llama3.2")
    elif LLM_MODE == "openai":
        model_name = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    else:
        model_name = LLM_MODE

    with tracer.start_as_current_span("llm.infer", kind=SpanKind.CLIENT) as span:
        span.set_attribute(attrs.GEN_AI_OPERATION_NAME, "chat")
        span.set_attribute(attrs.GEN_AI_SYSTEM, LLM_MODE)
        span.set_attribute(attrs.GEN_AI_REQUEST_MODEL, model_name)
        span.set_attribute(attrs.GEN_AI_RESPONSE_MODEL, model_name)
        span.set_attribute(attrs.PROMPT_VERSION, prompt_version)
        span.set_attribute(attrs.LLM_OBS_PROMPT, redact_text(prompt[:4000]))

        if LLM_MODE == "mock":
            prompt_lower = prompt.lower()

            # Simulate poor retrieval: irrelevant context must not produce
            # a confident customer-support answer.
            if "weather forecast" in prompt_lower:
                answer = (
                    "I could not find relevant information in the customer "
                    "support knowledge base to answer that question."
                )
            elif "refund" in prompt_lower and "refund policy" in prompt_lower:
                answer = (
                    "Refund requests can be submitted within 30 days of "
                    "purchase. Approved refunds are returned within "
                    "5-7 business days."
                )
            elif "billing" in prompt_lower or "payment" in prompt_lower:
                answer = (
                    "Billing queries receive an initial response within "
                    "24 business hours. Duplicate charges are high priority."
                )
            elif "pricing" in prompt_lower or "price" in prompt_lower:
                answer = (
                    "Our Basic plan costs $19/month, Pro costs $49/month, "
                    "and Enterprise pricing is custom."
                )
            elif "escalat" in prompt_lower:
                answer = (
                    "You can request ticket escalation if your issue "
                    "remains unresolved. Critical payment and account "
                    "access issues should be marked urgent."
                )
            elif any(k in prompt_lower for k in ("upi", "neft", "imps", "utr")):
                answer = (
                    "Failed UPI transactions typically auto-reverse within "
                    "T+1 to T+3 business days. Share your 12-character UTR "
                    "reference number if reversal exceeds 5 business days."
                )
            elif "gst" in prompt_lower or "gstin" in prompt_lower:
                answer = (
                    "GST-compliant tax invoices are available in the Billing "
                    "portal after settlement. Update your GSTIN before the "
                    "monthly billing cycle closes for future invoices."
                )
            elif "cancel" in prompt_lower or "downgrade" in prompt_lower:
                answer = (
                    "You can cancel or downgrade anytime from Account Settings "
                    "under Billing; access remains active until the end of "
                    "your current paid billing cycle."
                )
            elif any(k in prompt_lower for k in ("track", "awb", "shipment", "delivery")):
                answer = (
                    "Tracking updates appear within 6 hours of dispatch using "
                    "your order ID or AWB number. Metro delivery takes 2-4 "
                    "business days and non-metro takes 4-7 business days."
                )
            elif "chargeback" in prompt_lower or "dispute" in prompt_lower:
                answer = (
                    "Contact billing before filing a bank chargeback so we can "
                    "issue a direct reversal within 48 hours. Bank disputes "
                    "typically take 7-14 business days."
                )
            elif any(k in prompt_lower for k in ("otp", "kyc", "lockout", "locked out")):
                answer = (
                    "Login OTP codes expire after 10 minutes (max 3 resends/hour). "
                    "Never share full PAN, Aadhaar, or CVV in open chats; we send "
                    "masked verification links when KYC review is required."
                )
            else:
                answer = (
                    "I could not find enough information in the customer "
                    "support knowledge base to answer that question."
                )

            # Simulated time-to-first-token for offline observability exercises.
            simulated_ttft_ms = 120.0 if prompt_version == "v1" else 360.0

            await asyncio.sleep(simulated_ttft_ms / 1000)

            input_tokens = len(prompt.split()) // 2
            output_tokens = len(answer.split())
            token_count = max(1, input_tokens + output_tokens)

            if prompt_version == "v2":
                input_tokens *= 3
                output_tokens *= 3
                token_count *= 3

        elif LLM_MODE == "ollama":
            async with httpx.AsyncClient(timeout=60) as client:
                response = await client.post(
                    os.getenv("OLLAMA_URL", "http://localhost:11434/api/generate"),
                    json={
                        "model": model_name,
                        "prompt": prompt,
                        "stream": False,
                    },
                )
                response.raise_for_status()
                result = response.json()

            answer = result.get("response", "")
            input_tokens = int(result.get("prompt_eval_count", len(prompt.split()) // 2))
            output_tokens = int(result.get("eval_count", 0))
            token_count = input_tokens + output_tokens

        elif LLM_MODE == "openai":
            api_key = os.getenv("OPENAI_API_KEY")

            if not api_key:
                span.set_status(Status(StatusCode.ERROR, "OPENAI_API_KEY missing"))
                raise HTTPException(
                    status_code=503,
                    detail="OPENAI_API_KEY is required when LLM_MODE=openai",
                )

            async with httpx.AsyncClient(timeout=60) as client:
                response = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model_name,
                        "messages": [{"role": "user", "content": prompt}],
                    },
                )
                response.raise_for_status()
                result = response.json()

            answer = result["choices"][0]["message"]["content"]
            usage = result.get("usage", {})
            input_tokens = int(usage.get("prompt_tokens", 0))
            output_tokens = int(usage.get("completion_tokens", 0))
            token_count = int(usage.get("total_tokens", input_tokens + output_tokens))

        else:
            span.set_status(Status(StatusCode.ERROR, f"Unsupported LLM_MODE: {LLM_MODE}"))
            raise HTTPException(
                status_code=500,
                detail=f"Unsupported LLM_MODE: {LLM_MODE}",
            )

        elapsed_ms = (time.perf_counter() - start_time) * 1000
        ttft_ms = simulated_ttft_ms if LLM_MODE == "mock" else round(elapsed_ms, 2)
        cost_usd, cost_inr = _estimate_cost(model_name, input_tokens, output_tokens)
        cost_micro_usd = int(round(cost_usd * 1_000_000))
        high_cost = cost_micro_usd >= HIGH_COST_MICRO_USD
        route = _current_route.get()

        # Record metrics while the llm.infer span is active so exemplars attach trace_id/span_id.
        metric_labels = {
            "route": route,
            "model": model_name,
            "prompt_version": prompt_version,
        }
        obs_metrics.ttft_s.record(ttft_ms / 1000.0, metric_labels)
        obs_metrics.tokens.add(input_tokens, {**metric_labels, "direction": "input"})
        obs_metrics.tokens.add(output_tokens, {**metric_labels, "direction": "output"})
        obs_metrics.cost_usd.add(cost_usd, metric_labels)
        obs_metrics.cost_inr.add(cost_inr, metric_labels)

        span.set_attribute(attrs.GEN_AI_USAGE_INPUT_TOKENS, input_tokens)
        span.set_attribute(attrs.GEN_AI_USAGE_OUTPUT_TOKENS, output_tokens)
        span.set_attribute(attrs.LLM_OBS_TTFT_MS, ttft_ms)
        span.set_attribute(attrs.LLM_OBS_LATENCY_MS, round(elapsed_ms, 2))
        span.set_attribute(attrs.LLM_OBS_COST_USD, round(cost_usd, 8))
        span.set_attribute(attrs.LLM_OBS_COST_INR, round(cost_inr, 6))
        span.set_attribute(attrs.LLM_OBS_COST_MICRO_USD, cost_micro_usd)
        span.set_attribute(attrs.LLM_OBS_HIGH_COST, high_cost)
        span.set_attribute(attrs.LLM_OBS_COMPLETION, redact_text(answer[:4000]))
        span.set_attribute(attrs.LLM_OBS_ANSWER_EMPTY, answer == "")
        span.set_status(Status(StatusCode.OK))

    return {
        "answer": answer,
        "tokens": token_count,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": round(cost_usd, 8),
        "cost_inr": round(cost_inr, 6),
        "ttft_ms": ttft_ms,
        "model": LLM_MODE,
    }


# ---------------------------------------------------------
# Pipeline stage 4: Execute MCP tool
# ---------------------------------------------------------

async def execute_mcp_tool(
    tool_name: str,
    payload: dict[str, Any],
    incoming_traceparent: str | None = None,
    attempt: int = 1,
    retry_count: int = 1,
) -> dict[str, Any]:
    """Call the local MCP-style HTTP tool router with W3C traceparent propagation."""

    allowed_tools = {
        "lookup_policy",
        "lookup_pricing",
        "create_ticket",
    }

    if tool_name not in allowed_tools:
        raise HTTPException(status_code=400, detail="Unknown MCP tool")

    url = f"{MCP_BASE_URL}/mcp/tools/{tool_name}"
    parent_ctx = None
    current_span = trace.get_current_span()
    if (
        incoming_traceparent
        and (current_span is None or not current_span.get_span_context().is_valid)
    ):
        parent_ctx = extract({"traceparent": incoming_traceparent})

    with tracer.start_as_current_span(
        f"mcp.client.{tool_name}",
        context=parent_ctx,
        kind=SpanKind.CLIENT,
    ) as span:
        span.set_attribute(attrs.MCP_TOOL_NAME, tool_name)
        span.set_attribute(attrs.MCP_ATTEMPT, attempt)
        span.set_attribute(attrs.MCP_RETRY_COUNT, retry_count)
        span.set_attribute("http.request.method", "POST")
        span.set_attribute("url.full", url)
        span.set_attribute("tool.input", redact_text(json.dumps(payload, default=str)))

        headers: dict[str, str] = {}
        inject(headers)

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(url, json=payload, headers=headers)
        except Exception as exc:
            obs_metrics.mcp_tool_calls.add(1, {"tool": tool_name, "outcome": "error"})
            if attempt > 1:
                obs_metrics.mcp_retries.add(1, {"tool": tool_name, "outcome": "error"})
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            raise

        span.set_attribute("http.response.status_code", response.status_code)
        if response.is_error:
            obs_metrics.mcp_tool_calls.add(1, {"tool": tool_name, "outcome": "error"})
            if attempt > 1:
                obs_metrics.mcp_retries.add(1, {"tool": tool_name, "outcome": "error"})
            span.set_status(Status(StatusCode.ERROR, f"HTTP {response.status_code}"))
            raise HTTPException(
                status_code=response.status_code,
                detail="MCP tool request failed",
            )

        obs_metrics.mcp_tool_calls.add(1, {"tool": tool_name, "outcome": "ok"})
        if attempt > 1:
            obs_metrics.mcp_retries.add(1, {"tool": tool_name, "outcome": "ok"})
        data = response.json()
        span.set_attribute("tool.output", redact_text(json.dumps(data, default=str)))
        span.set_status(Status(StatusCode.OK))
        return data


# ---------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    global obs_metrics
    configure(
        service_name=SERVICE_NAME,
        otlp_endpoint=OTLP_ENDPOINT,
    )
    configure_logging(
        service_name=SERVICE_NAME,
        otlp_endpoint=OTLP_ENDPOINT,
        logger_name=SERVICE_NAME,
    )
    obs_metrics = configure_metrics(
        service_name=SERVICE_NAME,
        otlp_endpoint=OTLP_ENDPOINT,
    )
    init_replay_db()
    yield


app = FastAPI(
    title="Customer Support AI Demo",
    description="Offline-first LLM observability workshop application",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(mcp_router)


# ---------------------------------------------------------
# Health endpoint
# ---------------------------------------------------------

@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "llm_mode": LLM_MODE,
        "chaos_profile": ACTIVE_CHAOS_PROFILE,
    }


def _record_request_event(span: trace.Span, route: str, request: AskRequest) -> None:
    """Record a request.received span event containing raw PII fields to exercise redaction."""
    span.add_event(
        "request.received",
        attributes={
            "http.route": route,
            "request.question": request.question,
            "customer.contact": (
                f"email={request.email} phone={request.phone} pan={request.pan}"
            ),
        },
    )


def _record_request_metrics(
    route: str,
    model_name: str,
    prompt_version: str,
    status_code: int,
    duration_s: float,
    outcome: str,
) -> None:
    labels = {
        "route": route,
        "model": model_name,
        "prompt_version": prompt_version,
        "status_class": status_class(status_code),
        "outcome": outcome,
    }
    obs_metrics.requests.add(1, labels)
    obs_metrics.request_duration_s.record(duration_s, labels)
    if status_code >= 400:
        obs_metrics.errors.add(1, labels)


def _apply_post_inference_checks(
    span: trace.Span,
    result: dict[str, Any],
    prompt_version: str,
    route: str = "unknown",
) -> bool:
    """Detect silent HTTP 200 failures and v2 canned regressions after infer()."""
    if ACTIVE_CHAOS_PROFILE == "v2_regression":
        result["answer"] = (
            "Your request has been processed. Please contact support."
        )
        span.add_event("v2_regression.detected", attributes={attrs.PROMPT_VERSION: prompt_version})

    if ACTIVE_CHAOS_PROFILE == "silent_bad":
        result["answer"] = ""

    answer = str(result.get("answer", ""))
    answer_empty = answer == ""
    silent_failure = (
        answer_empty
        or ACTIVE_CHAOS_PROFILE == "v2_regression"
        or "could not find relevant information" in answer.lower()
    )
    span.set_attribute(attrs.LLM_OBS_ANSWER_EMPTY, answer_empty)
    span.set_attribute(attrs.LLM_OBS_SILENT_FAILURE, silent_failure)
    span.set_attribute(attrs.LLM_OBS_COMPLETION, redact_text(answer[:4000]))
    if silent_failure:
        if answer_empty:
            reason = "empty_answer"
        elif ACTIVE_CHAOS_PROFILE == "v2_regression":
            reason = "v2_regression"
        else:
            reason = "ungrounded_retrieval"
        obs_metrics.silent_failure.add(
            1,
            {
                "route": route,
                "model": str(result.get("model", LLM_MODE)),
                "prompt_version": prompt_version,
                "reason": reason,
            },
        )
        span.add_event(
            "silent_failure.detected",
            attributes={
                attrs.LLM_OBS_ANSWER_EMPTY: answer_empty,
                attrs.PROMPT_VERSION: prompt_version,
                "silent_failure.reason": reason,
            },
        )
        logger.warning(
            "silent_failure_flagged reason=%s answer_empty=%s prompt_version=%s chaos=%s",
            reason,
            answer_empty,
            prompt_version,
            ACTIVE_CHAOS_PROFILE or "none",
            extra={
                "event": "silent_failure.flagged",
                "reason": reason,
                "answer_empty": answer_empty,
                "prompt_version": prompt_version,
                "chaos_profile": ACTIVE_CHAOS_PROFILE or "none",
                "silent_failure": True,
            },
        )
    return silent_failure


# ---------------------------------------------------------
# Ask endpoint
# ---------------------------------------------------------

@app.post("/ask")
async def ask(
    request: AskRequest,
    traceparent: str | None = Header(default=None),
):
    """Basic customer-support question endpoint."""

    parent_ctx = extract({"traceparent": traceparent}) if traceparent else None
    effective_prompt_version = (
        "v2" if ACTIVE_CHAOS_PROFILE == "v2_regression"
        else request.prompt_version
    )

    req_start = time.perf_counter()
    route_token = _current_route.set("/ask")
    try:
        with tracer.start_as_current_span(
            "customer_support.ask",
            context=parent_ctx,
            kind=SpanKind.SERVER,
        ) as span:
            span.set_attribute("http.route", "/ask")
            span.set_attribute("http.request.method", "POST")
            span.set_attribute(attrs.LLM_OBS_ROUTE, "/ask")
            span.set_attribute(attrs.PROMPT_VERSION, effective_prompt_version)
            _record_request_event(span, "/ask", request)

            if ACTIVE_CHAOS_PROFILE == "rate_limit":
                span.set_attribute("http.response.status_code", 429)
                span.set_status(Status(StatusCode.ERROR, "Simulated rate limit"))
                _record_request_metrics(
                    "/ask",
                    LLM_MODE,
                    effective_prompt_version,
                    429,
                    time.perf_counter() - req_start,
                    "rate_limited",
                )
                logger.warning(
                    "request_rate_limited route=/ask email=%s phone=%s pan=%s",
                    request.email,
                    request.phone,
                    request.pan,
                    extra={"event": "http.rate_limit", "route": "/ask", "status_code": 429},
                )
                raise HTTPException(status_code=429, detail="Simulated rate limit")

            documents = await retrieve(request.question)
            prompt = construct_prompt(
                request.question,
                documents,
                effective_prompt_version,
            )
            result = await infer(prompt, effective_prompt_version)
            silent_failure = _apply_post_inference_checks(
                span, result, effective_prompt_version, route="/ask"
            )
            if "cost_usd" in result:
                span.set_attribute(attrs.LLM_OBS_COST_USD, result["cost_usd"])
                span.set_attribute(attrs.LLM_OBS_COST_INR, result["cost_inr"])
                cost_micro = int(round(result["cost_usd"] * 1_000_000))
                span.set_attribute(attrs.LLM_OBS_COST_MICRO_USD, cost_micro)
                span.set_attribute(attrs.LLM_OBS_HIGH_COST, cost_micro >= HIGH_COST_MICRO_USD)

            span.set_attribute(attrs.RETRIEVAL_DOC_COUNT, len(documents))
            span.set_attribute("http.response.status_code", 200)
            span.set_status(Status(StatusCode.OK))
            _record_request_metrics(
                "/ask",
                str(result.get("model", LLM_MODE)),
                effective_prompt_version,
                200,
                time.perf_counter() - req_start,
                "silent_failure" if silent_failure else "ok",
            )

            logger.info(
                "request_completed route=/ask status=200 prompt_version=%s question=%s email=%s phone=%s pan=%s",
                effective_prompt_version,
                request.question,
                request.email,
                request.phone,
                request.pan,
                extra={
                    "event": "request.completed",
                    "route": "/ask",
                    "status_code": 200,
                    "prompt_version": effective_prompt_version,
                    "retrieved_documents": len(documents),
                    "silent_failure": silent_failure,
                    "answer": result.get("answer", ""),
                    "email": request.email,
                    "phone": request.phone,
                    "pan": request.pan,
                },
            )

            return {
                **result,
                "retrieved_documents": len(documents),
                "prompt_version": effective_prompt_version,
            }
    finally:
        _current_route.reset(route_token)


# ---------------------------------------------------------
# RAG endpoint
# ---------------------------------------------------------

@app.post("/rag")
async def rag(
    request: AskRequest,
    traceparent: str | None = Header(default=None),
):
    parent_ctx = extract({"traceparent": traceparent}) if traceparent else None
    effective_prompt_version = (
        "v2" if ACTIVE_CHAOS_PROFILE == "v2_regression"
        else request.prompt_version
    )

    req_start = time.perf_counter()
    route_token = _current_route.set("/rag")
    try:
        with tracer.start_as_current_span(
            "customer_support.rag",
            context=parent_ctx,
            kind=SpanKind.SERVER,
        ) as span:
            span.set_attribute("http.route", "/rag")
            span.set_attribute("http.request.method", "POST")
            span.set_attribute(attrs.LLM_OBS_ROUTE, "/rag")
            span.set_attribute(attrs.PROMPT_VERSION, effective_prompt_version)
            _record_request_event(span, "/rag", request)

            if ACTIVE_CHAOS_PROFILE == "rate_limit":
                span.set_attribute("http.response.status_code", 429)
                span.set_status(Status(StatusCode.ERROR, "Simulated rate limit"))
                _record_request_metrics(
                    "/rag",
                    LLM_MODE,
                    effective_prompt_version,
                    429,
                    time.perf_counter() - req_start,
                    "rate_limited",
                )
                logger.warning(
                    "request_rate_limited route=/rag email=%s phone=%s pan=%s",
                    request.email,
                    request.phone,
                    request.pan,
                    extra={"event": "http.rate_limit", "route": "/rag", "status_code": 429},
                )
                raise HTTPException(status_code=429, detail="Simulated rate limit")

            documents = await retrieve(request.question)
            prompt = construct_prompt(
                request.question,
                documents,
                effective_prompt_version,
            )
            result = await infer(prompt, effective_prompt_version)
            silent_failure = _apply_post_inference_checks(
                span, result, effective_prompt_version, route="/rag"
            )
            if "cost_usd" in result:
                span.set_attribute(attrs.LLM_OBS_COST_USD, result["cost_usd"])
                span.set_attribute(attrs.LLM_OBS_COST_INR, result["cost_inr"])
                cost_micro = int(round(result["cost_usd"] * 1_000_000))
                span.set_attribute(attrs.LLM_OBS_COST_MICRO_USD, cost_micro)
                span.set_attribute(attrs.LLM_OBS_HIGH_COST, cost_micro >= HIGH_COST_MICRO_USD)

            sources = [document["id"] for document in documents]
            trust = _record_trust_and_incident(
                span,
                "/rag",
                request.question,
                documents,
                str(result.get("answer", "")),
                effective_prompt_version,
                silent_failure,
            )
            trace_id_hex = _trace_id_hex(span)
            span.set_attribute(attrs.RETRIEVAL_DOC_COUNT, len(documents))
            span.set_attribute("http.response.status_code", 200)
            span.set_status(Status(StatusCode.OK))
            _record_request_metrics(
                "/rag",
                str(result.get("model", LLM_MODE)),
                effective_prompt_version,
                200,
                time.perf_counter() - req_start,
                "silent_failure" if silent_failure else "ok",
            )

            logger.info(
                "request_completed route=/rag status=200 prompt_version=%s trust=%d(%s) question=%s email=%s phone=%s pan=%s",
                effective_prompt_version,
                trust["score"],
                trust["band"],
                request.question,
                request.email,
                request.phone,
                request.pan,
                extra={
                    "event": "request.completed",
                    "route": "/rag",
                    "status_code": 200,
                    "prompt_version": effective_prompt_version,
                    "retrieved_documents": len(documents),
                    "sources": ",".join(sources),
                    "silent_failure": silent_failure,
                    "trust_score": trust["score"],
                    "trust_band": trust["band"],
                    "answer": result.get("answer", ""),
                    "email": request.email,
                    "phone": request.phone,
                    "pan": request.pan,
                },
            )

            return {
                **result,
                "trace_id": trace_id_hex,
                "trust": trust,
                "sources": sources,
                "prompt_version": effective_prompt_version,
            }
    finally:
        _current_route.reset(route_token)


# ---------------------------------------------------------
# Agent endpoint
# ---------------------------------------------------------

@app.post("/agent")
async def agent(
    request: AgentRequest,
    traceparent: str | None = Header(default=None),
):
    parent_ctx = extract({"traceparent": traceparent}) if traceparent else None
    effective_prompt_version = (
        "v2" if ACTIVE_CHAOS_PROFILE == "v2_regression"
        else request.prompt_version
    )

    req_start = time.perf_counter()
    route_token = _current_route.set("/agent")
    try:
        with tracer.start_as_current_span(
            "customer_support.agent",
            context=parent_ctx,
            kind=SpanKind.SERVER,
        ) as span:
            span.set_attribute("http.route", "/agent")
            span.set_attribute("http.request.method", "POST")
            span.set_attribute(attrs.LLM_OBS_ROUTE, "/agent")
            span.set_attribute(attrs.PROMPT_VERSION, effective_prompt_version)
            _record_request_event(span, "/agent", request)

            if ACTIVE_CHAOS_PROFILE == "rate_limit":
                span.set_attribute("http.response.status_code", 429)
                span.set_status(Status(StatusCode.ERROR, "Simulated rate limit"))
                _record_request_metrics(
                    "/agent",
                    LLM_MODE,
                    effective_prompt_version,
                    429,
                    time.perf_counter() - req_start,
                    "rate_limited",
                )
                logger.warning(
                    "request_rate_limited route=/agent email=%s phone=%s pan=%s",
                    request.email,
                    request.phone,
                    request.pan,
                    extra={"event": "http.rate_limit", "route": "/agent", "status_code": 429},
                )
                raise HTTPException(status_code=429, detail="Simulated rate limit")

            documents = await retrieve(request.question)
            prompt = construct_prompt(
                request.question,
                documents,
                effective_prompt_version,
            )
            result = await infer(prompt, effective_prompt_version)

            question_lower = request.question.lower()

            if "price" in question_lower or "pricing" in question_lower:
                tool_name = "lookup_pricing"
                tool_payload = {"tier": "pro"}
            elif "ticket" in question_lower or "escalat" in question_lower:
                tool_name = "create_ticket"
                tool_payload = {
                    "customer_email": request.customer_email or request.email,
                    "issue": request.issue,
                    "priority": "normal",
                }
            else:
                tool_name = "lookup_policy"
                tool_payload = {"topic": request.question}

            tool_result = None

            retry_count = (
                3 if ACTIVE_CHAOS_PROFILE == "mcp_retry_loop" else 1
            )

            for attempt in range(1, retry_count + 1):
                if attempt > 1 or retry_count > 1:
                    logger.warning(
                        "mcp_retry_attempt tool=%s attempt=%d retry_count=%d is_retry=%s",
                        tool_name,
                        attempt,
                        retry_count,
                        attempt > 1,
                        extra={
                            "event": "mcp.retry_attempt",
                            "route": "/agent",
                            "tool_name": tool_name,
                            "attempt": attempt,
                            "retry_count": retry_count,
                            "is_retry": attempt > 1,
                            "chaos_profile": ACTIVE_CHAOS_PROFILE or "none",
                        },
                    )
                tool_result = await execute_mcp_tool(
                    tool_name,
                    tool_payload,
                    incoming_traceparent=traceparent,
                    attempt=attempt,
                    retry_count=retry_count,
                )

            silent_failure = _apply_post_inference_checks(
                span, result, effective_prompt_version, route="/agent"
            )
            if "cost_usd" in result:
                span.set_attribute(attrs.LLM_OBS_COST_USD, result["cost_usd"])
                span.set_attribute(attrs.LLM_OBS_COST_INR, result["cost_inr"])
                cost_micro = int(round(result["cost_usd"] * 1_000_000))
                span.set_attribute(attrs.LLM_OBS_COST_MICRO_USD, cost_micro)
                span.set_attribute(attrs.LLM_OBS_HIGH_COST, cost_micro >= HIGH_COST_MICRO_USD)

            trust = _record_trust_and_incident(
                span,
                "/agent",
                request.question,
                documents,
                str(result.get("answer", "")),
                effective_prompt_version,
                silent_failure,
            )
            trace_id_hex = _trace_id_hex(span)
            span.set_attribute(attrs.RETRIEVAL_DOC_COUNT, len(documents))
            span.set_attribute(attrs.MCP_TOOL_NAME, tool_name)
            span.set_attribute(attrs.MCP_RETRY_COUNT, retry_count)
            span.set_attribute("http.response.status_code", 200)
            span.set_status(Status(StatusCode.OK))
            _record_request_metrics(
                "/agent",
                str(result.get("model", LLM_MODE)),
                effective_prompt_version,
                200,
                time.perf_counter() - req_start,
                "silent_failure" if silent_failure else "ok",
            )

            logger.info(
                "request_completed route=/agent status=200 prompt_version=%s trust=%d(%s) tool=%s mcp_calls=%d question=%s email=%s phone=%s pan=%s issue=%s",
                effective_prompt_version,
                trust["score"],
                trust["band"],
                tool_name,
                retry_count,
                request.question,
                request.email,
                request.phone,
                request.pan,
                request.issue,
                extra={
                    "event": "request.completed",
                    "route": "/agent",
                    "status_code": 200,
                    "prompt_version": effective_prompt_version,
                    "retrieved_documents": len(documents),
                    "tool_name": tool_name,
                    "mcp_calls": retry_count,
                    "silent_failure": silent_failure,
                    "trust_score": trust["score"],
                    "trust_band": trust["band"],
                    "answer": result.get("answer", ""),
                    "email": request.email,
                    "phone": request.phone,
                    "pan": request.pan,
                    "issue": request.issue,
                },
            )

            return {
                **result,
                "trace_id": trace_id_hex,
                "trust": trust,
                "tool_name": tool_name,
                "tool_result": tool_result,
                "mcp_calls": retry_count,
                "prompt_version": effective_prompt_version,
            }
    finally:
        _current_route.reset(route_token)


def _trace_id_hex(span: trace.Span) -> str:
    ctx = span.get_span_context()
    return f"{ctx.trace_id:032x}" if ctx and ctx.is_valid else ""


def _failure_reason(answer: str) -> str | None:
    if answer == "":
        return "empty_answer"
    if ACTIVE_CHAOS_PROFILE == "v2_regression":
        return "v2_regression"
    if "could not find relevant information" in answer.lower():
        return "ungrounded_retrieval"
    return None


def _is_poor_docs(question: str, documents: list[dict[str, str]]) -> bool:
    if ACTIVE_CHAOS_PROFILE == "poor_retrieval" or not documents:
        return True
    qv = fake_embedding(question)
    top = max(
        cosine_similarity(qv, fake_embedding(f"{d['title']} {d['content']}"))
        for d in documents
    )
    return top < POOR_RETRIEVAL_THRESHOLD


def _retrieve_healthy(question: str) -> tuple[list[dict[str, str]], float, bool]:
    """Deterministic healthy retrieval against KNOWLEDGE_BASE (ignores active chaos)."""
    qv = fake_embedding(question)
    scored = [
        (
            round(cosine_similarity(qv, fake_embedding(f"{d['title']} {d['content']}")), 4),
            d,
        )
        for d in KNOWLEDGE_BASE
    ]
    scored.sort(key=lambda item: item[0], reverse=True)
    selected = [(s, d) for s, d in scored[:2] if s > 0]
    docs = [d for _, d in selected]
    top_score = selected[0][0] if selected else 0.0
    return docs, top_score, (len(docs) == 0 or top_score < POOR_RETRIEVAL_THRESHOLD)


def _record_trust_and_incident(
    span: trace.Span,
    route: str,
    question: str,
    documents: list[dict[str, str]],
    answer: str,
    prompt_version: str,
    silent_failure: bool,
    *,
    is_poor_override: bool | None = None,
    failure_reason_override: str | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    is_poor = _is_poor_docs(question, documents) if is_poor_override is None else is_poor_override
    reason = failure_reason_override if failure_reason_override is not None else (_failure_reason(answer) if silent_failure else None)
    trust = compute_trust_score(
        answer,
        documents,
        is_poor_retrieval=is_poor,
        silent_failure=silent_failure,
        failure_reason=reason,
        prompt_version=prompt_version,
    )
    span.set_attribute("llm_obs.trust_score", trust["score"])
    span.set_attribute("llm_obs.trust_band", trust["band"])
    obs_metrics.trust_score.record(
        trust["score"],
        {"route": route, "prompt_version": prompt_version},
    )
    tid = _trace_id_hex(span)
    if persist and tid:
        try:
            save_incident(
                trace_id=tid,
                route=route,
                question=redact_text(question),
                prompt_version=prompt_version,
                trust_score=trust["score"],
                trust_band=trust["band"],
                doc_ids=[d["id"] for d in documents],
            )
        except Exception as exc:
            logger.warning("replay_db_save_failed err=%s", exc)
    return trust


# ---------------------------------------------------------
# Chaos profile administration
# ---------------------------------------------------------

@app.post("/admin/chaos")
async def set_chaos(request: ChaosRequest):
    global ACTIVE_CHAOS_PROFILE

    if request.profile not in VALID_CHAOS_PROFILES:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Unknown chaos profile",
                "available_profiles": sorted(
                    profile for profile in VALID_CHAOS_PROFILES if profile
                ),
            },
        )

    ACTIVE_CHAOS_PROFILE = request.profile

    return {
        "active_profile": ACTIVE_CHAOS_PROFILE,
        "message": (
            "Chaos profile disabled"
            if ACTIVE_CHAOS_PROFILE is None
            else f"Chaos profile '{ACTIVE_CHAOS_PROFILE}' enabled"
        ),
    }


# ---------------------------------------------------------
# Minimal Time-Travel Replay endpoint (SQLite-backed)
# ---------------------------------------------------------

@app.post("/replay/{trace_id}")
async def replay_incident(
    trace_id: str,
    body: ReplayRequest | None = None,
):
    """Replay a stored incident deterministically with current healthy docs/config."""
    incident = load_incident(trace_id)
    if incident is None:
        raise HTTPException(
            status_code=404,
            detail=f"Incident trace_id '{trace_id}' not found in replay store",
        )

    overrides = body.overrides if body else {}
    replay_prompt_version = overrides.get("prompt_version") or incident["prompt_version"]
    doc_version = overrides.get("doc_version", "current-healthy")
    route = incident["route"]
    question = incident["question"]
    before_trust = int(incident["trust_score"])

    route_token = _current_route.set(route)
    try:
        with tracer.start_as_current_span(
            "customer_support.replay",
            kind=SpanKind.SERVER,
        ) as span:
            replay_trace_id = _trace_id_hex(span)
            span.set_attribute("llm_obs.replay_of", trace_id)
            span.set_attribute("llm_obs.route", route)
            span.set_attribute(attrs.PROMPT_VERSION, replay_prompt_version)
            span.set_attribute("replay.doc_version", doc_version)

            # Re-run deterministically against current healthy KNOWLEDGE_BASE (ignoring chaos).
            documents, top_score, is_poor = _retrieve_healthy(question)
            prompt = construct_prompt(question, documents, replay_prompt_version)
            result = await infer(prompt, replay_prompt_version)
            answer = str(result.get("answer", ""))
            replay_silent = (
                answer == "" or "could not find relevant information" in answer.lower()
            )
            trust = _record_trust_and_incident(
                span,
                route,
                question,
                documents,
                answer,
                replay_prompt_version,
                replay_silent,
                is_poor_override=is_poor,
                failure_reason_override="ungrounded_retrieval" if replay_silent else None,
                persist=False,
            )
            after_trust = int(trust["score"])
            passed = after_trust > before_trust

            span.set_attribute("replay.before_trust", before_trust)
            span.set_attribute("replay.after_trust", after_trust)
            span.set_attribute("replay.passed", passed)
            span.set_attribute(attrs.RETRIEVAL_DOC_COUNT, len(documents))
            span.set_attribute(attrs.RETRIEVAL_QUALITY_SCORE, top_score)
            span.set_attribute("http.response.status_code", 200)
            span.set_status(Status(StatusCode.OK))

            if passed:
                obs_metrics.replay_pass.add(
                    1,
                    {"route": route, "prompt_version": replay_prompt_version},
                )

            logger.info(
                "replay_completed original_trace_id=%s replay_trace_id=%s before=%d after=%d passed=%s prompt_version=%s",
                trace_id,
                replay_trace_id,
                before_trust,
                after_trust,
                passed,
                replay_prompt_version,
                extra={
                    "event": "replay.completed",
                    "route": route,
                    "replay_of": trace_id,
                    "prompt_version": replay_prompt_version,
                    "before_trust": before_trust,
                    "after_trust": after_trust,
                    "passed": passed,
                    "doc_version": doc_version,
                },
            )

            return {
                "original_trace_id": trace_id,
                "replay_trace_id": replay_trace_id,
                "route": route,
                "prompt_version": replay_prompt_version,
                "doc_version": doc_version,
                "before_trust": before_trust,
                "after_trust": after_trust,
                "trust": trust,
                "passed": passed,
                "sources": [d["id"] for d in documents],
                "answer": answer,
            }
    finally:
        _current_route.reset(route_token)
