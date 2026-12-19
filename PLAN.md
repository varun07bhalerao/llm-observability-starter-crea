# PLAN.md — Track 4: Observability for AI

> Hackathon repo: `llm-observability-starter-crea` (local clone; do **NOT** push to any remote).

## GOAL (must build and prove)

1. Instrument retrieval, prompt construction, LLM inference (`gen_ai.*` conventions), and outbound MCP HTTP tool calls across `/rag` and `/agent`, with W3C `traceparent`, so each request is **ONE connected Tempo trace**: `API -> Retrieval -> Prompt -> MCP tool -> LLM`.
2. Redact PII (emails, phone numbers, PAN IDs) before telemetry reaches Tempo and Loki.
3. Export bounded-cardinality RED, TTFT/latency, token usage, USD/INR cost, and `prompt_version` (`v1` vs `v2`) metrics with Prometheus exemplars. Never use `user_id`, `session_id`, `prompt`, or `trace_id` as metric labels.
4. Configure quality-aware `tail_sampling` in `docker/otel-lgtm/otelcol-config.yaml`, and Grafana Unified Alerting for silent HTTP 200 failures, poor retrieval, MCP retry loops, and `v2` prompt regressions.
5. Connect `mcp-grafana` (`http://localhost:3000`, `admin`/`admin`) for live fault investigation.

## KNOWN HIDDEN FAULTS

- Slow RAG retrieval
- Poor retrieval quality (empty / off-topic docs)
- 429 bursts
- Runaway MCP retry loops
- PII in prompts
- HTTP 200 silent hallucinations
- Bad `v2` prompt regression

## Files Reviewed

- `README.md`
- `PROBLEM_STATEMENT.md`
- `docs/demo-guide.md`
- `docs/instrumentation.md`
- `docker-compose.yml`
- `.env.example`
- `pyproject.toml`
- `demo/demo/server.py`
- `demo/demo/mcp_tools.py`
- `demo/demo/traffic.py`
- `sdk/llm_obs/*`
- `docker/otel-lgtm/*`
- `dashboards/provisioning/*`

## Repo findings

### 1. How each fault is triggered

All chaos faults are controlled by a global in-memory variable `ACTIVE_CHAOS_PROFILE` in `demo/demo/server.py`, toggled via `POST /admin/chaos` with JSON body `{"profile": "<name>" | null}` (no env var, query param, or header triggers chaos directly, except `prompt_version` in the JSON body for `v2` and PII fields in the JSON body).

| Fault | Trigger | Exact behavior in `demo/demo/server.py` |
| --- | --- | --- |
| Slow RAG retrieval | `POST /admin/chaos` `{"profile": "slow_rag"}` | In `retrieve()`, sleeps `await asyncio.sleep(2.1)` before scoring KB docs. |
| Poor retrieval quality | `POST /admin/chaos` `{"profile": "poor_retrieval"}` | In `retrieve()`, returns a single irrelevant doc: `{"id": "irrelevant-document", "title": "Unrelated Information", "content": "The weather forecast is sunny today."}`. |
| 429 bursts | `POST /admin/chaos` `{"profile": "rate_limit"}` | On `/ask`, `/rag`, `/agent`, immediately raises `HTTPException(status_code=429, detail="Simulated rate limit")`. |
| Runaway MCP retry loops | `POST /admin/chaos` `{"profile": "mcp_retry_loop"}` | On `/agent`, sets `retry_count = 3` (normally `1`) and calls `execute_mcp_tool(...)` 3 times in a loop; returns `"mcp_calls": 3`. |
| PII in prompts / requests | Request JSON body (default values on `AskRequest` / `AgentRequest`, and randomized in `traffic.py`) | Defaults: `email="alex@example.com"`, `phone="+91-9876543210"`, `pan="ABCDE1234F"`, plus `user_id="demo-user"`, `session_id="demo-session"`, and `AgentRequest.customer_email` (passed to `create_ticket` MCP tool). `traffic.py` sends realistic fake Indian/US emails, phones (`+91-...`, `+1-202-555-0147`), and PAN IDs (`ABCDE1234F`, `FGHIJ5678K`, `KLMNO9012P`). Note: `construct_prompt()` currently only embeds `context` and `question`, whereas `email`/`phone`/`pan` are on the request model and `customer_email` is sent to `/mcp/tools/create_ticket` and echoed back. |
| HTTP 200 silent hallucinations / empty answers | `POST /admin/chaos` `{"profile": "silent_bad"}` | On `/ask`, `/rag`, `/agent`, lets the pipeline finish and overwrites `result["answer"] = ""`, returning HTTP 200 with an empty answer. |
| Bad `v2` prompt regression | Request JSON body `"prompt_version": "v2"` **OR** `POST /admin/chaos` `{"profile": "v2_regression"}` | `effective_prompt_version` becomes `"v2"`. In `construct_prompt()`, `v2` uses a verbose prompt ("Be detailed and repeat relevant information where possible. Provide a lengthy explanation."). In `infer()` (mock mode), `v2` sets `simulated_ttft_ms = 360.0` (3x `v1`'s `120.0`) and multiplies `token_count *= 3`. When `ACTIVE_CHAOS_PROFILE == "v2_regression"`, `/ask`, `/rag`, and `/agent` also overwrite `result["answer"] = "Your request has been processed. Please contact support."`. |

`traffic.py` mixes 95% normal traffic and 5% random chaos traffic across `/ask`, `/rag`, `/agent`, calling `POST /admin/chaos` before and resetting to `null` after each chaos request.

**Note on headers & env vars:**
- `POST /agent` accepts an optional `traceparent: str | None = Header(default=None)` header, currently passed into `execute_mcp_tool(..., incoming_traceparent=traceparent)` where it is **unused**.
- Env vars in `docker-compose.yml` / `server.py` / `.env.example`: `LLM_MODE` (default `mock`; supports `mock`, `ollama`, `openai`), `OTLP_ENDPOINT` (compose sets `http://otel-lgtm:4317`, code default `http://localhost:4317`), `MCP_BASE_URL` (default `http://127.0.0.1:8000`), `OLLAMA_URL`, `OLLAMA_MODEL`, `OPENAI_API_KEY`, `OPENAI_MODEL`, `LLM_OBS_SERVICE_NAME` (in `.env.example`, though `server.py` hardcodes `"customer-support-demo"`).

### 2. What the mock LLM returns

In `demo/demo/server.py` (`infer()`, lines 233–280), when `LLM_MODE == "mock"`:
- Matches keywords in `prompt.lower()` (case-insensitive) against 6 branches:
  1. `"weather forecast"` → `"I could not find relevant information in the customer support knowledge base to answer that question."`
  2. `"refund"` and `"refund policy"` → `"Refund requests can be submitted within 30 days of purchase. Approved refunds are returned within 5-7 business days."`
  3. `"billing"` or `"payment"` → `"Billing queries receive an initial response within 24 business hours. Duplicate charges are high priority."`
  4. `"pricing"` or `"price"` → `"Our Basic plan costs $19/month, Pro costs $49/month, and Enterprise pricing is custom."`
  5. `"escalat"` → `"You can request ticket escalation if your issue remains unresolved. Critical payment and account access issues should be marked urgent."`
  6. fallback → `"I could not find enough information in the customer support knowledge base to answer that question."`
- Latency simulation: `simulated_ttft_ms = 120.0` for `v1`, `360.0` for `v2`; sleeps `simulated_ttft_ms / 1000`.
- Token count: `max(1, len(prompt.split()) // 2 + len(answer.split()))`, multiplied by `3` if `prompt_version == "v2"`.
- Return dict: `{"answer": answer, "tokens": token_count, "ttft_ms": simulated_ttft_ms, "model": "mock"}` (note: no separate input/output token counts yet, and `model` is literally `"mock"`).
- Endpoint wrappers add:
  - `/ask`: `retrieved_documents`, `prompt_version`
  - `/rag`: `sources` (list of doc IDs), `prompt_version`
  - `/agent`: `tool_name`, `tool_result`, `mcp_calls`, `prompt_version`
- In `sdk/llm_obs/pricing.py`, `compute_cost()` returns `0.0` for models starting with `("mock", "demo", "ollama")`, USD values for listed OpenAI/Anthropic/Google models, and `None` otherwise. No INR conversion exists yet.

### 3. Which spans and metrics already exist

**In `demo/demo/server.py`:**
- Only `configure(service_name="customer-support-demo", otlp_endpoint=OTLP_ENDPOINT)` is called in FastAPI `lifespan`, setting up a `TracerProvider` with `BatchSpanProcessor` + `OTLPSpanExporter` (gRPC).
- **Spans:** Exactly **1** span exists — `customer_support.ask` inside `POST /ask`, with only 2 attributes: `http.route="/ask"` and `prompt.version=effective_prompt_version`.
- `/rag`, `/agent`, `retrieve()`, `construct_prompt()`, `infer()`, `execute_mcp_tool()`, and `/mcp/tools/*` emit **no spans**.
- `demo/demo/server.py` does **not** use `LlmObsCallbackHandler` (it is LangChain-specific and the demo app doesn't use LangChain).
- **Metrics:** **Zero** application metrics exist (no `MeterProvider`, no counters/histograms, no exemplars, no `prometheus` client).
- **Logs:** **Zero** structured OTel/Loki logging exists (no `LoggerProvider`, no trace/span ID correlation).

**In `sdk/llm_obs/` (unused by `demo-app` except `configure()`):**
- `tracer.py`: `configure()` sets up **only** `TracerProvider` with gRPC `OTLPSpanExporter` and `BatchSpanProcessor` (no `MeterProvider`, no `LoggerProvider`, no propagator override).
- `attributes.py`: defines `gen_ai.system`, `gen_ai.request.model`, `gen_ai.request.max_tokens`, `gen_ai.request.temperature`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, plus `llm_obs.cost_usd`, `llm_obs.route`, `llm_obs.prompt`, `llm_obs.completion`, `llm_obs.retrieved_context`, `llm_obs.latency_ms`.
- `handler.py`: `LlmObsCallbackHandler` (LangChain `BaseCallbackHandler`) emits `llm.generate`, `chain.<name>`, `tool.<name>` spans, and attaches `llm_obs.retrieved_context` to parent chain span. Has a boolean `redact_content` flag (omits prompt/completion/tool input/output/retrieved context when `True`), **no** regex PII redaction for emails/phones/PANs.
- `pricing.py`: USD pricing table + `compute_cost()` + `known_models()`. No INR conversion.

### 4. How the MCP tool server is called

- `demo/demo/mcp_tools.py` defines a FastAPI `APIRouter(prefix="/mcp/tools")` with 3 `POST` endpoints: `/lookup_policy`, `/lookup_pricing`, `/create_ticket`.
- Mounted into the same FastAPI app via `app.include_router(mcp_router)` in `server.py`.
- **Called over HTTP** (not in-process): `execute_mcp_tool()` in `demo/demo/server.py` sends `httpx.AsyncClient(timeout=10).post(f"{MCP_BASE_URL}/mcp/tools/{tool_name}", json=payload)` (default `http://127.0.0.1:8000/mcp/tools/{tool_name}`).
- Currently **no** `traceparent` header is injected on the outbound HTTP request, and **no** span is created on either the client (`execute_mcp_tool`) or server (`/mcp/tools/*`) side. `incoming_traceparent` parameter is accepted by `execute_mcp_tool` but completely ignored.
- Tool selection in `/agent`:
  - `"price"` / `"pricing"` in question → `lookup_pricing` (`{"tier": "pro"}`)
  - `"ticket"` / `"escalat"` in question → `create_ticket` (`{"customer_email": request.customer_email or request.email, "issue": request.issue, "priority": "normal"}`) — note PII `customer_email` flows over HTTP and is echoed in the JSON response
  - otherwise → `lookup_policy` (`{"topic": request.question}`)

### 5. What the collector config and Grafana provisioning currently contain

**`docker/otel-lgtm/otelcol-config.yaml`:**
- **Receivers:**
  - `otlp`: gRPC `0.0.0.0:4317`, HTTP `0.0.0.0:4318` (CORS `http://*`)
  - `prometheus/collector`: self-scrapes `127.0.0.1:8888` every `1s`
- **Extensions:** `health_check` on `0.0.0.0:13133/ready`
- **Processors:** **only `batch`** (placeholders/TODOs for `tail_sampling` and PII redaction processors)
- **Exporters:**
  - `otlp_http/metrics` → `http://127.0.0.1:9090/api/v1/otlp` (insecure)
  - `otlp_http/traces` → `http://127.0.0.1:4418` (insecure)
  - `otlp_http/logs` → `http://127.0.0.1:3100/otlp` (insecure)
  - `otlp_grpc/profiles` → `http://127.0.0.1:4040` (insecure)
  - `debug/metrics`, `debug/traces`, `debug/logs` (defined, not wired into pipelines)
- **Pipelines:**
  - `traces`: `[otlp]` → `[batch]` → `[otlp_http/traces]`
  - `metrics`: `[otlp, prometheus/collector]` → `[batch]` → `[otlp_http/metrics]`
  - `logs`: `[otlp]` → `[batch]` → `[otlp_http/logs]`
  - `profiles`: `[otlp]` → `[otlp_grpc/profiles]`

**`dashboards/provisioning/datasources/otel-lgtm.yaml`:**
- Provisions 3 datasources (no dashboards or alerting rules directory yet):
  - `Prometheus` (`uid: prometheus`, `http://127.0.0.1:9090`, `timeInterval: 15s`, `exemplarTraceIdDestinations` mapping `trace_id` → `tempo`)
  - `Tempo` (`uid: tempo`, `http://127.0.0.1:3200`, `tracesToLogsV2` querying Loki by `service_name` + `trace_id`, `serviceMap` → `prometheus`, `nodeGraph: true`, `lokiSearch` → `loki`)
  - `Loki` (`uid: loki`, `http://127.0.0.1:3100`, `derivedFields` regex `trace_id` → `tempo`)

**`docker-compose.yml`:**
- `otel-lgtm` (`grafana/otel-lgtm:latest`, `mem_limit: 1g`): exposes `3000`, `4317`, `4318`; mounts `otelcol-config.yaml` and `dashboards/provisioning/datasources`. (Note: Prometheus `9090`, Tempo `3200`, and Loki `3100` are **not** published on host ports — they can be queried via Grafana's datasource proxy API on `http://localhost:3000/api/datasources/proxy/uid/{prometheus|tempo|loki}/...` or via `docker exec`.)
- `demo-app` (`mem_limit: 256m`): exposes `8000`, `LLM_MODE=mock`, `OTLP_ENDPOINT=http://otel-lgtm:4317`.

**Dependencies (`demo/pyproject.toml` & `sdk/pyproject.toml`):**
- `demo`: `llm-obs-sdk`, `fastapi>=0.115.0`, `uvicorn>=0.30.0`, `httpx>=0.27.0`
- `sdk`: `opentelemetry-api>=1.24.0`, `opentelemetry-sdk>=1.24.0`, `opentelemetry-exporter-otlp-proto-grpc>=1.24.0`, `langchain-core>=0.2.0`
- Not yet installed: OTel metrics/logs exporters (`opentelemetry-exporter-otlp-proto-grpc` already includes metrics & logs exporters), FastAPI/HTTPX auto-instrumentation (if desired), or custom propagator/processor code.

## Live baseline (`docker compose up --build -d`)

- **Status:** **Blocked / Failed during image pull** (no code modified).
- **Command run:** `docker compose -f "D:\girthub repo from grafana\llm-observability-starter-crea\docker-compose.yml" up --build -d`
- **Failure:** Pulling `grafana/otel-lgtm:latest` failed after ~34 minutes with:
  ```text
  bc788faa37b7 Downloading 216.6MB
  short read: expected 945219916 bytes but got 216594044: unexpected EOF
  ```
- Smaller layers (`498b8d3fe942`, `ba8343fc5b13`, `57f2653a94e6`, `4a34b7f4ac37`) completed, while the ~945 MB layer `bc788faa37b7` timed out / dropped at ~216.6 MB.
- Because `otel-lgtm` did not pull, neither container started, and `/ask`, `/rag`, and `/agent` could not be hit yet.
- **Note on local Docker cache:** `grafana/otel-lgtm:latest` is not cached locally yet. However, standalone Grafana stack images **are** already cached locally (`grafana/grafana:latest`, `grafana/loki:latest`, `grafana/tempo:latest`, `prom/prometheus:latest`, `grafana/alloy:latest`, `prom/alertmanager:latest`, `python:3.11-slim`).
- **Next options:**
  1. Retry `docker compose up --build -d` on a faster/more stable network to pull `grafana/otel-lgtm:latest`.
  2. Or (in the implementation step, if preferred) run the already-cached standalone LGTM + Alloy containers locally so you don't need to download the 945 MB all-in-one image.

### Expected baseline once the stack starts (from static code inspection)

- **Tempo:** Only `POST /ask` will emit a single span (`customer_support.ask` with `http.route="/ask"` and `prompt.version`). `/rag`, `/agent`, `retrieve()`, `construct_prompt()`, `infer()`, `execute_mcp_tool()`, and `/mcp/tools/*` will emit **0** spans.
- **Loki:** **0** application logs (no `LoggerProvider` or log handler exports to OTLP).
- **Prometheus:** **0** application metrics (no `MeterProvider` or Prometheus exporter; only collector self-metrics from `127.0.0.1:8888`).

## Implementation Progress

### Phase 1 — Instrumentation & PII Hygiene (Done)
- Created reusable `sdk/llm_obs/redact.py` (emails, Indian phones `(?:\+91[\s-]?)?[6-9]\d{9}`, PAN `[A-Z]{5}[0-9]{4}[A-Z]`, Aadhaar-style 12-digit numbers; skips `trace_id`, `span_id`, `traceparent`, timestamps).
- Applied redaction in 3 layers: `RedactingSpanExporter` (spans & events), `RedactingOtlpLoggingHandler` + `RedactingJsonFormatter` (structured OTLP logs → Loki), and `transform/redact_pii` OTTL safety net in `docker/otel-lgtm/otelcol-config.yaml` (RE2-compatible, scoped strictly to prompt/body/message/tool/contact fields).
- Instrumented `/ask`, `/rag`, `/agent`, `retrieve()`, `construct_prompt()`, `infer()` (`gen_ai.*`), `execute_mcp_tool()`, and `/mcp/tools/*`.
- Verified live via local cached stack (`docker-compose.local.yml`, ports `13000/13100/13200/14317/14318/18000/19090/12346` to avoid colliding with `aether-*`): **0 raw PII leaks** in Tempo and Loki across app traffic and raw unredacted Alloy OTTL canary.

### Phase 2 — Distributed Tracing & Log Correlation (Done)
- W3C `traceparent` propagated via `opentelemetry.propagate.inject` on outbound MCP HTTP calls and extracted on `/mcp/tools/*` so `mcp.server.<tool>` nests directly inside `mcp.client.<tool>`.
- Added structured JSON logs with `trace_id` & `span_id` for `retrieval.empty`, `retrieval.poor`, `mcp.retry_attempt`, `http.rate_limit` (429), and `silent_failure.flagged`.
- Updated `dashboards/provisioning/datasources/otel-lgtm.yaml` (and `docker/local/datasources.yaml`) with bidirectional Tempo ↔ Loki links (`tracesToLogsV2` + `label` and `regex` `derivedFields`).
- Verified live: single connected Tempo traces for `/rag` (8 spans), `/agent` (14 spans), and `mcp_retry_loop` (26 spans); exact `trace_id` and `span_id` matches in Loki; Grafana `/api/datasources` serving both `tracesToLogsV2` and `derivedFields`.

### Phase 3 — Metrics, Cardinality, Exemplars, USD/INR Cost & Tail Sampling (Done)
- Added `sdk/llm_obs/metrics.py` (OTel `MeterProvider` + `TraceBasedExemplarFilter` + explicit histogram buckets + bounded label allowlist), USD/INR conversion in `sdk/llm_obs/pricing.py` (`USD_TO_INR=84.0`, mock mode shadow cost uses `MOCK_PRICING_MODEL=gpt-4o` while `compute_cost("mock")` remains `0.0`).
- Recorded all histograms/counters while OTel spans are active (`OTEL_METRICS_EXEMPLAR_FILTER=trace_based`).
- Added `spanmetrics` connector **before** `tail_sampling` (and `AGGREGATION_TEMPORALITY_CUMULATIVE`, `metrics_flush_interval=5s`) in both `docker/local/config.alloy` and `docker/otel-lgtm/otelcol-config.yaml`.
- Tail sampling policies (`decision_wait=4s`): `keep-errors` (`ERROR`), `keep-slow` (`latency >= 1000ms`), `keep-high-cost` (`llm_obs.cost_micro_usd >= 700`), `keep-low-quality` (`retrieval.is_poor == true`), `keep-silent-failure` (`llm_obs.silent_failure == true`), `keep-many-spans-retry-loop` (`min_spans = 16`), `sample-healthy-10pct` (`10%` probabilistic).
- Before vs. after savings documented in `docs/sampling-results.md`: **`456 -> 124` spans (-72.8%)**, **`42 -> 12` traces (-71.4%)**, **`389,615 -> 117,316` B (-69.9%)**, with **100% survival (2/2 each)** on all 6 fault profiles (`slow_rag`, `poor_retrieval`, `rate_limit`, `mcp_retry_loop`, `silent_bad`, `v2_regression`).
- Exemplars verified live: `llm_obs_request_duration_seconds_bucket` (24 exemplars) and `llm_obs_ttft_seconds_bucket` (20 exemplars), sample `trace_id` values open directly in Tempo (`found_in_tempo=True`).
- Zero forbidden labels (`user_id`, `session_id`, `prompt`, `question`, `email`, `phone`, `pan`, `trace_id`, `span_id`) found on any metric series.
- *(Fix during Phase 4 verification: Alloy `config.alloy` requires `aggregation_temporality = "CUMULATIVE"`, not `"AGGREGATION_TEMPORALITY_CUMULATIVE"`; fixed and verified `traces_span_metrics_calls_total` counts cumulatively pre-sampling.)*

#### Exact Exported Prometheus Metric Names (use in Phase 4 alerts & Phase 5 dashboards)

| Signal | Exact Prometheus Metric Name | Bounded Labels |
| --- | --- | --- |
| Requests (RED) | `llm_obs_requests_total` | `route`, `model`, `prompt_version`, `status_class`, `outcome` |
| Errors (RED) | `llm_obs_errors_total` | `route`, `model`, `prompt_version`, `status_class`, `outcome` |
| Duration (RED, exemplars) | `llm_obs_request_duration_seconds_{bucket,count,sum}` | `route`, `model`, `prompt_version`, `status_class`, `outcome` |
| TTFT (exemplars) | `llm_obs_ttft_seconds_{bucket,count,sum}` | `route`, `model`, `prompt_version` |
| Tokens | `llm_obs_tokens_total` | `route`, `model`, `prompt_version`, `direction` (`input`/`output`) |
| Cost (USD) | `llm_obs_cost_usd_total` | `route`, `model`, `prompt_version` |
| Cost (INR) | `llm_obs_cost_inr_total` | `route`, `model`, `prompt_version` |
| Retrieval quality score | `llm_obs_retrieval_quality_score_{bucket,count,sum}` | `route`, `outcome` |
| Retrieval doc count | `llm_obs_retrieval_doc_count_{bucket,count,sum}` | `route`, `outcome` |
| Silent HTTP 200 failures | `llm_obs_silent_failure_total` | `route`, `model`, `prompt_version`, `reason` (`empty_answer`/`v2_regression`/`ungrounded_retrieval`) |
| MCP tool calls | `llm_obs_mcp_tool_calls_total` | `tool`, `outcome` |
| MCP retries | `llm_obs_mcp_retries_total` | `tool`, `outcome` |
| Spanmetrics RED (pre-sampling) | `traces_span_metrics_calls_total` | `service_name`, `span_name`, `http_route`, `http_response_status_code`, `prompt_version`, `status_code` |
| Spanmetrics latency (pre-sampling) | `traces_span_metrics_duration_milliseconds_{bucket,count,sum}` | `service_name`, `span_name`, `http_route`, `http_response_status_code`, `prompt_version`, `status_code` |

### Phase 4 — Grafana Unified Alerting & Fault Detection (Done)
- Provisioned 5 rules in `dashboards/provisioning/alerting/llm-obs-rules.yaml`, mounted into Grafana in `docker-compose.local.yml` (`/etc/grafana/provisioning/alerting:ro`).
- Folder: `LLM Observability` | Group: `llm_obs_alerts` | Eval interval: `10s` (must be divisible by Grafana's 10s scheduler tick) | `for: 1m` | `noDataState: OK` | `execErrState: Error` (surfaces broken queries/Prometheus issues without faking app alerts).
- Every rule uses `instant: true`, `range: false` (preventing stale trailing samples from keeping alerts stuck firing), a minimum traffic rate guard, and annotations (`summary`, `description`, `tempo_url`, `loki_url`, `runbook`).

| Alert UID | Title | Threshold | Rate Window | Noise Guard |
| --- | --- | --- | --- | --- |
| `llm_obs_silent_200` | Silent HTTP 200 Failure Rate High | `> 0.10` (10%) | `2m` | `sum(rate(llm_obs_requests_total[2m])) > 0.05` |
| `llm_obs_poor_retrieval` | Poor Retrieval Quality Share High | `> 0.25` (25%, `outcome=~"empty\|poor"`, threshold `0.20`) | `2m` | `sum(rate(llm_obs_retrieval_quality_score_count[2m])) > 0.05` |
| `llm_obs_mcp_retry_loop` | MCP Retry Loop Detected | `> 0.50` retries / `/agent` req | `2m` | `sum(rate(llm_obs_requests_total{route="/agent"}[2m])) > 0.03` |
| `llm_obs_v2_regression` | Prompt v2 Cost Regression vs v1 | `> 1.8×` USD/req vs `v1` | `5m` | `v2 > 0.01` and `v1 > 0.01` req/s |
| `llm_obs_hard_failures` | Hard Failures or High p95 Latency | error rate `> 0.05` (5%) OR p95 `> 1.0s` | `2m` | `sum(rate(llm_obs_requests_total[2m])) > 0.05` |

- Live verification: all 5 rules loaded with `health=ok`, transitioned `inactive → pending → firing` within `70s` under fault bursts, and cleared cleanly back to `inactive` under quiet traffic with zero false pages (after switching query `A` to `instant: true` and removing `mode: dropNN`).

### Phase 5 — Provisioned Dashboard, `mcp-grafana` & Cold-Start Verification (Done — All 5 Phases Complete)
- Created light-themed provisioned dashboard (`dashboards/provisioning/dashboards/provider.yaml` + `json/llm-observability.json`, `uid: llm-obs-overview`, `style: light`, `6` rows, `17` panels) mounted read-only in `docker-compose.local.yml` with `GF_USERS_DEFAULT_THEME: light`.
- Updated `README.md` with Track 4 submission reference tables (all Prometheus metrics + bounded labels, all 5 alert rule UIDs/thresholds/windows, all 6 fault triggers + inspection locations).
- Pulled `mcp/grafana:latest` and verified all **4 live checks** against `http://host.docker.internal:13000` (`admin`/`admin` basic auth):
  1. `list_datasources` → `loki`, `prometheus`, `tempo` (`isError=False`)
  2. `query_prometheus` (`llm_obs_requests_total`, `endTime="now"`) → live series returned (`isError=False`)
  3. `query_loki_logs` (`{service_name="customer-support-demo"}`) → redacted structured JSON logs returned (`isError=False`)
  4. `grafana_api_request` → Tempo `/api/datasources/proxy/uid/tempo/api/search?limit=5` (`200`, `12` inspected traces) & `/api/traces/<id>` (`200`, full span waterfall). *(Note: `mcp/grafana:latest` ships 65 tools without a standalone `get_trace` tool; Tempo queries route through `grafana_api_request`.)*
- Cold-start test (`docker compose -f docker-compose.local.yml down -v && docker compose -f docker-compose.local.yml up --build -d`): all 6 containers healthy, datasources (`tracesToLogsV2`, `derivedFields`, `exemplarTraceIdDestinations`), all 5 `instant: true` alert rules, and the 6-row dashboard loaded automatically with zero manual clicks.
- Post-cold-start sanity probe (`/rag`, `/agent` both `200`) + `silent_bad` burst verified `llm_obs_silent_200` transitions `inactive → pending → firing` at `t+70s` under `instant: true` while the other 4 rules remain `inactive`.
