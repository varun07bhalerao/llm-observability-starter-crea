# Quality-Aware Tail Sampling Results

Measured live on the local stack (`docker-compose.local.yml`, `grafana/alloy:1.23.0`, `grafana/tempo:3.0.0`, `prom/prometheus:3.17.0`).

## Workload (identical for OFF and ON runs)

**42 deterministic requests** with sequential W3C `traceparent` IDs (`a000...` for OFF, `b000...` for ON):
- **30 routine healthy `v1` requests** (`10 /ask`, `10 /rag`, `10 /agent` with well-matching refund query)
- **12 fault / high-signal requests:**
  - `2 × slow_rag` (`/rag`, ~2.1s sleep)
  - `2 × poor_retrieval` (`/rag`, irrelevant weather document)
  - `2 × rate_limit` (`/ask`, HTTP `429`, span status `ERROR`)
  - `2 × mcp_retry_loop` (`/agent`, 3 MCP tool calls / 26 spans per trace)
  - `2 × silent_bad` (`/ask`, HTTP `200`, empty answer)
  - `2 × v2_regression` (`/rag`, `prompt_version=v2`, 3× tokens/cost + canned answer)

Pipeline ordering guarantees `spanmetrics` runs **before** `tail_sampling`:
`otlp` → `transform/redact_pii` → (`spanmetrics` → `batch` → Prometheus) **+** (`tail_sampling` → `batch` → Tempo).

## Before vs. After Comparison

| Metric | `tail_sampling` **OFF** | `tail_sampling` **ON** | Delta / Savings |
| --- | ---: | ---: | ---: |
| `otelcol_receiver_accepted_spans_total` | `456` | `456` | `0` (identical workload) |
| `otelcol_exporter_sent_spans_total` | `456` | `124` | **-332 spans (-72.8%)** |
| Tempo traces stored | `42 / 42` | `12 / 42` | **-30 traces (-71.4%)** |
| Tempo serialized JSON bytes | `389,615` B | `117,316` B | **-272,299 B (-69.9%)** |
| Healthy `v1` traces kept (target `10%`) | `30 / 30` | `0 / 30`* | Dropped routine noise |

*\*Probabilistic 10% sampling hashes `trace_id`; across 30 sequential IDs (`b000...0001`–`002a`) 0 fell in the 10% bucket (expected ~3 on random UUIDs).*

## Fault-Survivor Breakdown (`tail_sampling` ON)

| Fault Scenario | Policy Matched | Kept | Survival Rate |
| --- | --- | ---: | ---: |
| `slow_rag` (2.1s latency) | `keep-slow` (`latency >= 1000ms`) | `2 / 2` | **100%** |
| `poor_retrieval` (irrelevant doc) | `keep-low-quality` (`retrieval.is_poor == true`) | `2 / 2` | **100%** |
| `rate_limit` (HTTP 429) | `keep-errors` (`status_code == ERROR`) | `2 / 2` | **100%** |
| `mcp_retry_loop` (26 spans) | `keep-many-spans-retry-loop` (`min_spans = 16`) | `2 / 2` | **100%** |
| `silent_bad` (HTTP 200 empty) | `keep-silent-failure` (`llm_obs.silent_failure == true`) | `2 / 2` | **100%** |
| `v2_regression` (high cost + canned) | `keep-high-cost` (`llm_obs.cost_micro_usd >= 700`) + `keep-silent-failure` | `2 / 2` | **100%** |

## Policy Decision Counters (Alloy `/metrics`)

From `otelcol_processor_tail_sampling_count_traces_sampled_total`:
- `keep-errors`: `sampled=2`, `not_sampled=48`
- `keep-high-cost`: `sampled=2`, `not_sampled=48`
- `keep-low-quality`: `sampled=2`, `not_sampled=48`
- `keep-many-spans-retry-loop`: `sampled=2`, `not_sampled=48`
- `keep-silent-failure`: `sampled=5`, `not_sampled=45`
- `keep-slow`: `sampled=2`, `not_sampled=48`
- `sample-healthy-10pct`: `sampled=0`, `not_sampled=50`

*(Total decisions exceed 42 because background/earlier in-flight spans or duplicate trace IDs from sibling spans settled across the 4s `decision_wait` window.)*
