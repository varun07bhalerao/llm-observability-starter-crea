
"""Generate synthetic customer-support traffic for the observability demo."""

import argparse
import asyncio
import json
import os
import random
import uuid
from pathlib import Path

import httpx

BASE_URL = os.getenv("DEMO_BASE_URL", "http://127.0.0.1:8000")
DEMO_DATA_DIR = Path(
    os.getenv("DEMO_DATA_DIR", str(Path(__file__).resolve().parent.parent / "data"))
)


def _load_questions() -> list[str]:
    queries_path = DEMO_DATA_DIR / "support_queries.json"
    if queries_path.is_file():
        with queries_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list) and data:
            return [str(q) for q in data]
    return [
        "Can I get a refund for my recent purchase?",
        "How long does a billing issue take to resolve?",
        "What is included in the Pro pricing plan?",
        "I need help escalating my support ticket.",
    ]


QUESTIONS = _load_questions()

CHAOS_PROFILES = [
    "slow_rag",
    "poor_retrieval",
    "rate_limit",
    "mcp_retry_loop",
    "silent_bad",
    "v2_regression",
]

FAKE_CUSTOMERS = [
    {
        "email": "alex.sharma@example.com",
        "phone": "+91-9876543210",
        "pan": "ABCDE1234F",
    },
    {
        "email": "riya.patel@example.com",
        "phone": "+91-9123456780",
        "pan": "FGHIJ5678K",
    },
    {
        "email": "sam.wilson@example.com",
        "phone": "+1-202-555-0147",
        "pan": "KLMNO9012P",
    },
]


async def send_request(
    client: httpx.AsyncClient,
    endpoint: str,
    chaos_profile: str | None = None,
    question: str | None = None,
) -> None:
    customer = random.choice(FAKE_CUSTOMERS)

    payload = {
        "question": question or random.choice(QUESTIONS),
        "user_id": f"user-{uuid.uuid4().hex[:8]}",
        "session_id": f"session-{uuid.uuid4().hex[:8]}",
        "email": customer["email"],
        "phone": customer["phone"],
        "pan": customer["pan"],
        "prompt_version": "v2" if chaos_profile == "v2_regression" else "v1",
    }

    try:
        if chaos_profile:
            # TODO(attendee): Instrument chaos-profile traffic separately.
            await client.post(
                "/admin/chaos",
                json={"profile": chaos_profile},
            )

        response = await client.post(endpoint, json=payload)
        print(
            f"{endpoint:8} | "
            f"chaos={chaos_profile or 'none':16} | "
            f"status={response.status_code}"
        )

    except httpx.HTTPError as exc:
        print(f"{endpoint} | request failed: {exc}")


async def run_traffic(
    total_requests: int,
    interval: float,
    chaos_rate: float = 0.05,
    endpoints: list[str] | None = None,
    include_pii_first: bool = False,
) -> None:
    target_endpoints = endpoints or ["/ask", "/rag", "/agent"]

    async with httpx.AsyncClient(
        base_url=BASE_URL,
        timeout=30.0,
    ) as client:
        # Reset any previously active chaos profile.
        await client.post("/admin/chaos", json={"profile": None})

        # Optionally include all synthetic PII queries up front to showcase live redaction.
        pii_queries = [
            q for q in QUESTIONS
            if any(tok in q for tok in ("@example", "+91", "PAN ", "2345 6789 0123", "4567-8901-2345"))
        ] if include_pii_first else []

        for index in range(total_requests):
            chaos_profile = (
                random.choice(CHAOS_PROFILES)
                if chaos_rate > 0 and random.random() < chaos_rate
                else None
            )

            if chaos_profile == "mcp_retry_loop":
                endpoint = "/agent"
            elif chaos_profile in {"slow_rag", "poor_retrieval"}:
                endpoint = "/rag"
            elif chaos_profile in {"rate_limit", "v2_regression"}:
                endpoint = "/ask"
            elif chaos_profile == "silent_bad":
                endpoint = random.choice(target_endpoints)
            else:
                endpoint = random.choice(target_endpoints)

            question = pii_queries[index] if index < len(pii_queries) else None
            await send_request(client, endpoint, chaos_profile, question=question)

            # Reset chaos after each request to avoid contaminating
            # subsequent normal requests.
            if chaos_profile:
                await client.post("/admin/chaos", json={"profile": None})

            await asyncio.sleep(interval)

    print(f"\nFinished generating {total_requests} requests (dataset={len(QUESTIONS)} queries).")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate synthetic customer-support traffic."
    )
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--interval", type=float, default=0.2)
    parser.add_argument("--no-chaos", action="store_true", help="Send healthy traffic only")
    parser.add_argument("--endpoints", default="/ask,/rag,/agent", help="Comma-separated routes")
    parser.add_argument("--include-pii-first", action="store_true", help="Send synthetic PII queries first")
    args = parser.parse_args()

    endpoints = [ep.strip() for ep in args.endpoints.split(",") if ep.strip()]
    chaos_rate = 0.0 if args.no_chaos else 0.05
    asyncio.run(
        run_traffic(
            args.requests,
            args.interval,
            chaos_rate=chaos_rate,
            endpoints=endpoints,
            include_pii_first=args.include_pii_first,
        )
    )


if __name__ == "__main__":
    main()
