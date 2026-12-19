# LLM Observability Starter Kit

A lightweight, self-hosted observability starter kit for LLM applications. Monitor traces, model usage, latency, errors, and AI workflows locally using OpenTelemetry and Grafana.

The project helps developers understand what happens inside their AI applications, troubleshoot issues, and explore LLM observability without depending on external monitoring platforms.

## The Problem

Teams building AI applications often lack visibility into their systems:

- **Limited visibility:** It is difficult to understand what happens inside LLM calls, chains, and tool executions.
- **Debugging challenges:** Slow responses, failed requests, and unexpected model behavior are difficult to investigate.
- **Usage and cost tracking:** Developers need visibility into token usage and estimated model costs.
- **Lack of centralized monitoring:** Teams need a shared place to inspect traces, metrics, and logs.
- **Vendor dependency:** Teams may prefer to keep their observability data within their own infrastructure.

## Architecture

The starter kit uses OpenTelemetry and the lightweight `grafana/otel-lgtm` stack.

```mermaid
flowchart LR
    A["FastAPI Support AI<br/>/ask · /rag · /agent · MCP"] --> B["OpenTelemetry + llm_obs SDK"]
    B --> C["OTLP<br/>4317 / 4318"]
    C --> D["Grafana OTel LGTM"]
    D --> E["Grafana<br/>Dashboards and Exploration"]
    F["Developers"] --> E
```

The `grafana/otel-lgtm` container provides a local observability stack with Grafana, Tempo, Loki, Prometheus, and an OpenTelemetry Collector.

## Quick Start

### Prerequisites

- Docker Desktop
- Python 3.11+
- Git

### 1. Clone the repository

```bash
git clone https://github.com/grafanamumbai/llm-observability-starter.git
cd llm-observability-starter
```

### 2. Configure environment variables (optional)

`LLM_MODE=mock` is enabled by default so no OpenAI API key is required. Optionally copy `.env.example`:

```bash
cp .env.example .env
```

### 3. Start the stack

```bash
docker compose up --build -d
```

*(If local Docker hits a TLS proxy during build, run `DOCKER_BUILDKIT=0 docker compose build`.)*

This starts the lightweight `grafana/otel-lgtm` stack and the offline `demo-app` (`http://localhost:8000`).

### 4. Generate traffic & explore Grafana

```bash
uv run python demo/demo/traffic.py --requests 100 --interval 0.2
```

Open Grafana at **http://localhost:3000** (`admin` / `admin`) or Swagger API docs at **http://localhost:8000/docs**. For a detailed walkthrough, see [docs/demo-guide.md](docs/demo-guide.md).

## Instrumentation

The SDK provides a callback handler for instrumenting LangChain applications.

Example:

```python
from llm_obs import configure, LlmObsCallbackHandler

tracer = configure(
    service_name="my-app",
    otlp_endpoint="http://localhost:4317",
)

handler = LlmObsCallbackHandler(
    tracer=tracer,
    route="/chat",
)

answer = chain.invoke(
    {"question": "What is LLM observability?"},
    config={"callbacks": [handler]},
)
```

The handler captures telemetry from supported LLM, chain, and tool execution events.

See [docs/instrumentation.md](docs/instrumentation.md) for setup instructions and examples.

## Grafana MCP Setup

This project supports integration with the Grafana MCP server (`mcp-grafana`) so AI assistants and MCP-compatible clients can interact with Grafana.

Teams are expected to configure `mcp-grafana` to connect to their local Grafana instance:

```text
http://localhost:3000
```

Make sure the Grafana stack is running before configuring the MCP server. Follow the official [Grafana MCP documentation](https://github.com/grafana/mcp-grafana) for installation, authentication, and client configuration.

## Configuration

Environment variables and local configuration are documented in `.env.example`.

The OpenTelemetry endpoints exposed by the local stack are:

| Component        | Endpoint                |
| ---------------- | ----------------------- |
| Grafana          | `http://localhost:3000` |
| OTLP gRPC        | `localhost:4317`        |
| OTLP HTTP        | `http://localhost:4318` |
| Demo application | `http://localhost:8000` |

## Project Structure

```text
llm-observability-starter/
│
├── sdk/
│   ├── llm_obs/
│   │   ├── handler.py
│   │   ├── pricing.py
│   │   ├── tracer.py
│   │   └── attributes.py
│   └── tests/
│
├── demo/
│   └── demo/
│       ├── server.py
│       ├── mcp_tools.py
│       └── traffic.py
│
├── dashboards/
│   └── provisioning/
│
├── docs/
│   ├── demo-guide.md
│   └── instrumentation.md
│
├── docker-compose.yml
├── .env.example
├── PROBLEM_STATEMENT.md
└── README.md
```

## Running Tests

Install the project dependencies:

```bash
uv sync
```

Run the test suite:

```bash
uv run pytest
```

## Track 4 Submission Reference

### Custom Prometheus Metrics (Bounded Cardinality)

> Never uses `user_id`, `session_id`, `prompt`, `question`, `email`, `phone`, `pan`, or `trace_id` as metric labels. Exemplars (`OTEL_METRICS_EXEMPLAR_FILTER=trace_based`) link latency and TTFT buckets straight to Tempo traces.

| Signal | Prometheus Metric Name | Allowed Bounded Labels |
| --- | --- | --- |
| Requests (RED) | `llm_obs_requests_total` | `route`, `model`, `prompt_version`, `status_class`, `outcome` |
| Errors (RED) | `llm_obs_errors_total` | `route`, `model`, `prompt_version`, `status_class`, `outcome` |
| Request Duration (RED, exemplars) | `llm_obs_request_duration_seconds_{bucket,count,sum}` | `route`, `model`, `prompt_version`, `status_class`, `outcome` |
| Time to First Token (exemplars) | `llm_obs_ttft_seconds_{bucket,count,sum}` | `route`, `model`, `prompt_version` |
| Tokens | `llm_obs_tokens_total` | `route`, `model`, `prompt_version`, `direction` (`input`/`output`) |
| Cost (USD) | `llm_obs_cost_usd_total` | `route`, `model`, `prompt_version` |
| Cost (INR, `USD_TO_INR=84.0`) | `llm_obs_cost_inr_total` | `route`, `model`, `prompt_version` |
| Retrieval Quality Score | `llm_obs_retrieval_quality_score_{bucket,count,sum}` | `route`, `outcome` |
| Retrieval Doc Count | `llm_obs_retrieval_doc_count_{bucket,count,sum}` | `route`, `outcome` |
| Silent HTTP 200 Failures | `llm_obs_silent_failure_total` | `route`, `model`, `prompt_version`, `reason` (`empty_answer`/`v2_regression`/`ungrounded_retrieval`) |
| MCP Tool Calls | `llm_obs_mcp_tool_calls_total` | `tool`, `outcome` |
| MCP Retries | `llm_obs_mcp_retries_total` | `tool`, `outcome` |
| Pre-sampling Spanmetrics RED | `traces_span_metrics_calls_total` | `service_name`, `span_name`, `http_route`, `http_response_status_code`, `prompt_version`, `status_code` |
| Pre-sampling Spanmetrics Latency | `traces_span_metrics_duration_milliseconds_{bucket,count,sum}` | `service_name`, `span_name`, `http_route`, `http_response_status_code`, `prompt_version`, `status_code` |

### Provisioned Alert Rules (`folder: LLM Observability`, `group: llm_obs_alerts`)

Evaluated every `10s` (`instant: true`, `for: 1m`, `noDataState: OK`, `execErrState: Error`), with Tempo/Loki Explore links and runbook annotations:

| Alert Rule UID | Title | Threshold | Window | Noise Guard |
| --- | --- | --- | --- | --- |
| `llm_obs_silent_200` | Silent HTTP 200 Failure Rate High | `> 0.10` (10%) | `2m` | `sum(rate(llm_obs_requests_total[2m])) > 0.05` |
| `llm_obs_poor_retrieval` | Poor Retrieval Quality Share High | `> 0.25` (`outcome=~"empty\|poor"`, cutoff `0.20`) | `2m` | `sum(rate(llm_obs_retrieval_quality_score_count[2m])) > 0.05` |
| `llm_obs_mcp_retry_loop` | MCP Retry Loop Detected | `> 0.50` retries / `/agent` req | `2m` | `sum(rate(llm_obs_requests_total{route="/agent"}[2m])) > 0.03` |
| `llm_obs_v2_regression` | Prompt v2 Cost Regression vs v1 | `> 1.8×` USD/req vs `v1` | `5m` | `v2 > 0.01` and `v1 > 0.01` req/s |
| `llm_obs_hard_failures` | Hard Failures or High p95 Latency | error rate `> 0.05` OR p95 `> 1.0s` | `2m` | `sum(rate(llm_obs_requests_total[2m])) > 0.05` |

### Hidden Fault Triggers & Where to Inspect

| Fault | Trigger | Where to Inspect |
| --- | --- | --- |
| Slow RAG retrieval | `POST /admin/chaos` `{"profile": "slow_rag"}` | Row 2 Latency (exemplar → Tempo `rag.retrieve` ~2.1s), `llm_obs_hard_failures`, Tempo `keep-slow` |
| Poor retrieval quality | `POST /admin/chaos` `{"profile": "poor_retrieval"}` | Row 3 Quality Score & Doc Count, `llm_obs_poor_retrieval`, Loki `event="retrieval.poor"`, Tempo `retrieval.is_poor=true` |
| 429 bursts | `POST /admin/chaos` `{"profile": "rate_limit"}` | Row 1 Error Rate, `llm_obs_hard_failures`, Loki `event="http.rate_limit"`, Tempo `status=ERROR` |
| Runaway MCP retry loops | `POST /admin/chaos` `{"profile": "mcp_retry_loop"}` | Row 3 MCP Retries/req, `llm_obs_mcp_retry_loop`, Loki `event="mcp.retry_attempt"`, Tempo 26-span `/agent` trace |
| Silent HTTP 200 failures | `POST /admin/chaos` `{"profile": "silent_bad"}` | Row 1 Silent 200 Rate, Row 3 by `reason=empty_answer`, `llm_obs_silent_200`, Loki `event="silent_failure.flagged"` |
| Prompt `v2` regression | `prompt_version: "v2"` or `{"profile": "v2_regression"}` | Row 2 TTFT (`v1` vs `v2`), Row 4 Cost/Req & Tokens (`3×`), `llm_obs_v2_regression`, Tempo `prompt.version=v2` |

*(Tail-sampling before/after savings are documented in [docs/sampling-results.md](docs/sampling-results.md): `456 → 124` spans, `-72.8%`, with `100%` survival across all 6 fault profiles.)*

## Problem Statement

For the project's goals, expected functionality, and contribution context, see [PROBLEM_STATEMENT.md](PROBLEM_STATEMENT.md).

## Ground Rules for Participants

- **Work locally or in your own private copy/fork.** Do **not** push finished dashboards, instrumentation solutions, or pull requests back to this starter repository.
- Review [PROBLEM_STATEMENT.md](PROBLEM_STATEMENT.md) for mandatory Track 4 deliverables and judging criteria.

## License

See the repository for license information.
